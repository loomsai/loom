"""Profile rows of `loom.knowledge_source_rules` on clickhouse-local against the production
table: every exclusion reader skips them in SQL (the active rows, the rule ids, the rules
version and the ruled sources), the read that blanks a removed source's rows takes them,
and the rule number and the next version still pass every row."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from server.knowledge.domain.source_rules import Rule
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_rules as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed"),
    pytest.mark.source_controls,  # the real statements, not the unit stubs
]

ORG, NS = "acme", "legal"
AT = datetime(2026, 12, 13, 13, 0)  # naive UTC, as the client sends it
# A profile row's version past ClickHouse's clock, so the next version must pass it.
AHEAD = 4 * 10**18
DECKS = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="decks",
    kind="gdrive",
    source_id="11111111-2222-4333-8444-000000000001",
)
NOTES = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="notes",
    kind="notion",
    source_id="11111111-2222-4333-8444-000000000002",
)


def _row(src: KnowledgeSource, rule_id: str, kind: str, version: int) -> dict[str, object]:
    if kind == "title_contains":
        rule = Rule(rule_id, kind, {"text": "Salary"}, ("t:salary",), "", "", AT)
    else:  # a profile row: a JSON value and no match keys
        rule = Rule(rule_id, kind, {"pattern": "ACME-[0-9]+"}, (), "", "", AT)
    return store.rule_row(src, rule, actor="human:ana@acme.com", version=version)


async def _kept(tmp_path: Path) -> KeptCH:
    ch = KeptCH(tmp_path, ddl("knowledge_source_rules"))
    await store.insert(
        [
            _row(DECKS, "r_1", "title_contains", 10),
            _row(DECKS, "p_reference_a", "reference", 20),
            _row(DECKS, "p_profile", "profile", AHEAD),
            _row(NOTES, "p_facet_b", "facet", AHEAD + 1),
        ],
        ch=ch,
    )
    return ch


async def test_every_exclusion_reader_skips_profile_rows(tmp_path: Path) -> None:
    ch = await _kept(tmp_path)
    rows = await store.read_active(ORG, NS, ["decks", "notes"], ch=ch)
    assert [r["rule_id"] for r in rows] == ["r_1"]
    assert await store.rules_version(ORG, NS, "decks", ch=ch) == 10
    assert await store.rules_version(ORG, NS, "notes", ch=ch) == 0
    keys = [(NS, "decks"), (NS, "notes")]
    assert await store.active_rule_ids(ORG, keys, ch=ch) == {(NS, "decks", DECKS.source_id, "r_1")}
    assert await store.ruled_sources(ch=ch) == {(ORG, NS, "decks", DECKS.source_id)}


async def test_the_blanking_read_takes_profile_rows(tmp_path: Path) -> None:
    ch = await _kept(tmp_path)
    rows = await store.read_active(ORG, NS, ["decks", "notes"], with_profile=True, ch=ch)
    assert [(r["source_name"], r["rule_id"], r["kind"]) for r in rows] == [
        ("decks", "p_profile", "profile"),
        ("decks", "p_reference_a", "reference"),
        ("decks", "r_1", "title_contains"),
        ("notes", "p_facet_b", "facet"),
    ]


async def test_the_rule_number_and_the_next_version_pass_every_row(tmp_path: Path) -> None:
    ch = await _kept(tmp_path)
    assert await store.next_rule_no(ORG, NS, "decks", ch=ch) == 2
    assert await store.next_rule_no(ORG, NS, "notes", ch=ch) == 1
    assert await store.rules_next_version(ORG, NS, "decks", ch=ch) == AHEAD + 1
    assert await store.rules_next_version(ORG, NS, ch=ch) == AHEAD + 2
