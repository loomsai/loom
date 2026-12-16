"""An aggregate is never aliased to a column the same statement filters on.

`argMin(provenance, …) AS provenance` next to `provenance IN
{prov:Array(String)}` makes ClickHouse 26.x resolve the alias into the
aggregate and reject the statement with ILLEGAL_AGGREGATION (code 184), so
every filtered `facts.list` (and `conversation.threads`) call would fail.
This test pins the alias and the row key the handler reads back."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest


class _StubCH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._rows = rows

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return self._rows if len(self.calls) == 1 else []


@pytest.mark.asyncio
async def test_facts_list_provenance_filter_does_not_shadow_the_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as mod

    ch = _StubCH(
        [
            {
                "subject": "user",
                "relation": "likes",
                "object": "tea",
                "co_occur": 2,
                "last_seen": datetime(2026, 1, 1, tzinfo=UTC),
                "provenance_tier": "extracted",
            }
        ]
    )
    monkeypatch.setattr(mod, "get_client", lambda: ch)
    out = await mod.handle_facts_list(
        FactsListInput(org="o", namespace="n", provenance=["extracted"])
    )
    sql, params = ch.calls[0]
    assert "AS provenance_tier" in sql and "AS provenance\n" not in sql
    assert "provenance IN {prov:Array(String)}" in sql and params["prov"] == ["extracted"]
    assert out.rows[0].provenance == "extracted"


@pytest.mark.asyncio
async def test_document_links_aliases_name_no_column() -> None:
    """Every statement of `document_links`: no `AS <name>` takes the name of a column of
    either links table, so the bounds, the `IN` tuples and `ORDER BY` read the stored
    columns in key order."""
    from server.knowledge.store import document_links as store
    from tests.unit.ch_fake import RecordingCH
    from tests.unit.schema_ddl import column_names

    key = ("docs", "kb/page.md", "derived_from", "0f4e6b0a-5d7e-4c1a-9a51-3c0d6c9b2e11")
    row = store.link_row(
        org="o", namespace=key[0], source_uri=key[1], kind=key[2], edge_id=key[3], target_key=9
    )
    ch = RecordingCH(strict=False)
    await store.of_documents("o", [key[:2]], include_ended=True, ch=ch)
    await store.naming("o", [("docs", "kb/a.md")], kind="derived_from", limit=10, ch=ch)
    await store.indexed_keys("o", [row], ch=ch)
    await store.next_org("", ch=ch)
    await store.slice_end("o", key, 100, ch=ch)
    await store.page("o", key, key, n=100, ch=ch)
    names = {*column_names("document_links"), *column_names("document_link_targets")}
    assert len(ch.calls) == 6
    for s in ch.calls:
        aliases = set(re.findall(r"\bAS\s+(\w+)", s.sql, re.I))
        assert not aliases & names, (aliases & names, s.sql)
