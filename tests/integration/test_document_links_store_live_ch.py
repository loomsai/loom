"""The links leg's reads on a real ClickHouse: paging an org's edges by the sort key, whose
`kind` is an enum and `edge_id` a UUID, visits every live edge once; the reverse lookup
of a page's edges finds exactly the ones whose reverse row exists; a reverse read decides
on the edges' newest versions.

A defect these fail on: a bound compared as text where the key orders by UUID (edges
skipped or read twice), a reverse lookup that answers another page's keys, and an ended
edge served by a reverse read.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core.datetimes import naive_utc_now_ms  # noqa: E402
from server.knowledge.domain.document_links import target_key  # noqa: E402
from server.knowledge.store import document_links  # noqa: E402
from tests.integration._in_process import run  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

NS = "links-live"


def _edge(org: str, page: str, source: str) -> document_links.LinkRow:
    return document_links.link_row(
        org=org,
        namespace=NS,
        source_uri=page,
        kind="derived_from",
        edge_id=str(uuid.uuid4()),
        target_namespace=NS,
        target_uri=source,
        target_key=target_key(org, NS, source),
        target_revision=1,
        target_revision_now=1,
    )


def test_paging_visits_every_live_edge_once(ch_client: Any) -> None:
    org = unique_org("links-page")
    edges = [_edge(org, "kb/big.md", f"kb/s{i}.md") for i in range(300)]
    edges += [_edge(org, f"kb/p{i}.md", "kb/s0.md") for i in range(5)]

    async def pages() -> list[str]:
        await document_links.insert(edges)
        seen: list[str] = []
        after = None
        while True:
            upto = await document_links.slice_end(org, after, 100)
            seen += [r["edge_id"] for r in await document_links.page(org, after, upto, n=100)]
            if upto is None:
                return seen
            after = upto

    seen = run(pages)
    assert sorted(seen) == sorted(e["edge_id"] for e in edges)


def test_reverse_reads_find_the_page_keys_and_decide_on_the_newest_version(
    ch_client: Any,
) -> None:
    org = unique_org("links-rev")
    named = [_edge(org, f"kb/p{i}.md", "kb/t.md") for i in range(3)]
    other = _edge(org, "kb/q.md", "kb/u.md")

    async def reads() -> tuple[set[Any], list[str], list[str]]:
        await document_links.insert([*named, other])
        indexed = await document_links.indexed_keys(org, named)
        before = await document_links.naming(org, [(NS, "kb/t.md")], kind="derived_from", limit=10)
        ended = document_links.link_row(named[0], tombstoned_at=naive_utc_now_ms())
        await document_links.insert([ended])
        after = await document_links.naming(org, [(NS, "kb/t.md")], kind="derived_from", limit=10)
        return indexed, [r["edge_id"] for r in before], [r["edge_id"] for r in after]

    indexed, before, after = run(reads)
    assert indexed == {document_links.edge_key(e) for e in named}
    assert sorted(before) == sorted(e["edge_id"] for e in named)
    assert sorted(after) == sorted(e["edge_id"] for e in named[1:])


def test_a_per_target_read_takes_the_first_pages_of_each_target_alone(ch_client: Any) -> None:
    """A target with many pages built from it leaves another target its own share."""
    org = unique_org("links-each")
    crowded = [_edge(org, f"kb/p{i:02}.md", "kb/t.md") for i in range(30)]
    quiet = [_edge(org, f"kb/q{i}.md", "kb/u.md") for i in range(2)]

    async def read() -> list[document_links.LinkRow]:
        await document_links.insert([*crowded, *quiet])
        targets = [(NS, "kb/t.md"), (NS, "kb/u.md")]
        return await document_links.naming(
            org, targets, kind="derived_from", limit=10, per_target=5
        )

    rows = run(read)
    by_target = {
        uri: sorted(r["source_uri"] for r in rows if r["target_uri"] == uri)
        for uri in ("kb/t.md", "kb/u.md")
    }
    assert by_target == {
        "kb/t.md": [f"kb/p{i:02}.md" for i in range(5)],
        "kb/u.md": ["kb/q0.md", "kb/q1.md"],
    }
