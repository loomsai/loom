"""The decision-link pass's edge reads, run as real SQL on clickhouse-local against the
link table and its reverse view: the planner's read by decision key and the sweep's by
target key each take every live edge of a key, however many documents rest on it.

A defect these fail on: a per-key cap that plans some of a decision's documents and
records the key planned, so the others are never marked."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain.document_links import target_key
from server.knowledge.store import document_links
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

D = "decision:3f9a0c2e7b1d4a55"
E = "decision:0011223344556677"
RESTING = 1_500  # more documents than any per-key cap the reads once had


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    return KeptCH(
        tmp_path,
        ddl("document_links"),
        ddl("document_link_targets"),
        view("document_link_targets_mv"),
    )


def _edge(uri: str, key: str, *, dns: str = "n") -> Any:
    return document_links.link_row(
        org="o",
        namespace="docs",
        source_uri=uri,
        kind="rests_on",
        edge_id=str(uuid.uuid4()),
        declared_by="frontmatter",
        target_namespace=dns,
        target_uri=key,
        target_key=target_key("o", dns, key),
    )


async def _insert_copies(ch: KeptCH, edge: Any, n: int) -> None:
    """`n` copies of `edge`, each from its own document `p<i>.md` with its own id, in one
    statement: the fake's insert runs a process a row."""
    picks = {
        "source_uri": "concat('p', toString(number), '.md')",
        "edge_id": "generateUUIDv4(number)",
    }
    data = json.dumps(dict(edge), default=str)
    await ch.execute(
        f"INSERT INTO {document_links.TABLE} ({', '.join(edge)})"
        f" SELECT {', '.join(picks.get(c, c) for c in edge)}"
        f" FROM format(JSONEachRow, $${data}$$) AS edge, numbers({n}) AS copies"
    )


async def test_both_reads_take_every_live_edge_of_a_key(ch: KeptCH) -> None:
    ended = _edge("ended.md", D)
    await _insert_copies(ch, _edge("", D), RESTING)
    await document_links.insert([_edge("e.md", E), _edge("other-ns.md", D, dns="m"), ended], ch=ch)
    await document_links.insert(
        [document_links.link_row(ended, tombstoned_at=datetime(2026, 3, 1))], ch=ch
    )
    named = await document_links.naming("o", [("n", D)], kind="rests_on", limit=None, ch=ch)
    assert {e["source_uri"] for e in named} == {f"p{i}.md" for i in range(RESTING)}
    assert len(named) == RESTING
    edges, last = await document_links.linked_slice("o", "n", after=0, limit=10, ch=ch)
    assert last is None
    by_key: dict[str, int] = {}
    for e in edges:
        by_key[e["target_uri"]] = by_key.get(e["target_uri"], 0) + 1
    assert by_key == {D: RESTING, E: 1}
