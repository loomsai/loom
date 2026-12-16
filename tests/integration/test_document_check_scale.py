"""The document check at the scale it is built for (PRD §7): a namespace of 50,000
documents, their sections embedded at 3,072 dimensions.

The rows are written straight to ClickHouse: every document's record holds a section,
a second section whose text is the same in every document (shared boilerplate), links
(one in 500 to a missing document) and its sizes (one in 1,000 over both budgets).
Sections of one document in 100 repeat the embeddings of the document before it, and of
one in 1,000 its text. The default report runs every document check with 5,000 sections
embedded, and `finding: near_duplicate_sections` compares 20,000. Each is held to its
budget times `latency_budget_multiplier`, every statement to `STATEMENT_MEMORY` in
`system.query_log`, and the finding's own allocations to `PEAK_BYTES` (tracemalloc,
numpy's included). `pytest -s` prints the figures.
"""

from __future__ import annotations

import statistics
import time
import tracemalloc
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from server.knowledge.domain import check_rules
from server.knowledge.domain.anchor_grammar import PARSE_VERSION
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.slow, pytest.mark.asyncio]

DOCUMENTS = 50_000
INLINE_DOCUMENTS = 2_500  # two embedded sections each: SECTIONS_INLINE
FULL_DOCUMENTS = 10_000  # SECTIONS_MAX
DIM = 3_072
DEFAULT_BUDGET_S = 1.0  # the default report's document checks
FINDING_BUDGET_S = 3.5  # `finding: near_duplicate_sections` at 20,000 sections
STATEMENT_MEMORY = 256 << 20
PEAK_BYTES = 100 << 20  # verification included (D-110)
RUNS = 3

_URI = "concat('guide/', leftPad(toString({n}), 6, '0'), '.md')"
_DOCUMENTS = f"""
    INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version, revision,
                                content_sha256, actor)
    SELECT {{org:String}}, {{ns:String}}, {_URI.format(n="number")} AS uri, 'text', [], 1, 1,
           lower(hex(SHA256(uri))), 'human:it@example.com'
    FROM numbers({DOCUMENTS})
"""
# A section's text hash: one document in 1,000 holds the text of the one before it.
_SETUP_BODY = (
    f"lower(hex(SHA256(concat({_URI.format(n='number - (number % 1000 = 1)')}, ':setup'))))"
)
_PARSES = f"""
    INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version, revision,
                                      content_sha256, parse_version, sections, md_links,
                                      content_bytes, section_bytes, version)
    SELECT {{org:String}}, {{ns:String}}, {_URI.format(n="number")} AS uri, 1, 1,
           lower(hex(SHA256(uri))), {PARSE_VERSION},
           [('t', ['Doc'], 0, 1, 0, 30, '', '', '', ''),
            ('s1', ['Doc', 'Setup'], 1, 2, 30, 1030, {_SETUP_BODY}, '', '', ''),
            ('s2', ['Doc', 'License'], 2, 2, 1030, 1530, 'license', '', '', '')],
           [('s1', 5, 'next.md', '', {_URI.format(n=f"(number + 1) % {DOCUMENTS}")}, ''),
            ('s1', 6, 'other.md', '',
             if(number % 500 = 0, concat('guide/missing-', toString(number), '.md'), uri), '')],
           if(number % 1000 = 7, 40000, 1530),
           if(number % 1000 = 7, [30, 9000, 500], [30, 1000, 500]), 1
    FROM numbers({DOCUMENTS})
"""
# Three chunks a document: two of its Setup section, one of its License section. One
# document in 100 repeats the Setup chunks' embeddings of the document before it.
_CHUNKS = f"""
    INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, tags,
                             chunk_metadata, embedding_model, embedding_dim, embedding,
                             doc_version)
    SELECT {{org:String}}, {{ns:String}}, {_URI.format(n="d")}, c, repeat('x', 500), [],
           concat('{{"section_idx": ', toString(s), ', "section_path": ',
                  if(s = 1, '["Doc", "Setup"]', '["Doc", "License"]'),
                  ', "char_start": ', toString(30 + 500 * c), '}}'),
           {{model:String}}, {DIM},
           arrayMap(i -> (cityHash64(seed, s, c, i) % 2001) / 1000 - 1, range({DIM})), 1
    FROM (SELECT {{first:UInt64}} + intDiv(number, 3) AS d, number % 3 AS c,
                 if(c < 2, 1, 2) AS s, d - (s = 1 AND d % 100 = 1) AS seed
          FROM numbers({{rows:UInt64}}))
"""


@pytest.fixture
async def scaled(ch_client: Any) -> AsyncIterator[dict[str, Any]]:
    """The org, namespace and embedding model, with every document and record written and
    the first INLINE_DOCUMENTS documents embedded."""
    from server.core.ch import get_client
    from server.embedding import get_embedder

    await get_client().connect()
    org, ns = unique_org("doc-scale"), f"docs-{uuid.uuid4().hex[:8]}"
    params = {"org": org, "ns": ns, "model": str(get_embedder().model_name)}
    ch_client.command(_DOCUMENTS, parameters=params)
    ch_client.command(_PARSES, parameters=params)
    _embed(ch_client, params, 0, INLINE_DOCUMENTS)
    yield params


def _embed(ch: Any, params: dict[str, Any], first: int, last: int) -> None:
    ch.command(_CHUNKS, parameters={**params, "first": first, "rows": 3 * (last - first)})


def _logged(ch: Any, tag: str) -> list[dict[str, Any]]:
    """What `system.query_log` recorded of each statement whose comment starts with `tag`."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    rows = ch.query(
        "SELECT read_rows, read_bytes, memory_usage, query_duration_ms,"
        " substring(replaceRegexpAll(query, '\\\\s+', ' '), 1, 70)"
        " FROM system.query_log WHERE type = 'QueryFinish' AND startsWith(log_comment, {tag:String})"
        " ORDER BY memory_usage DESC",
        parameters={"tag": tag},
    ).result_rows
    keys = ("read_rows", "read_bytes", "memory_usage", "ms", "query")
    return [dict(zip(keys, r, strict=True)) for r in rows]


async def _timed(
    ch: Any, name: str, run: Callable[[], Awaitable[Any]]
) -> tuple[Any, float, list[dict[str, Any]]]:
    """One warm-up run, then RUNS runs, each under a query tag of its own: the last
    answer, the median seconds and the statements of the last run. Prints the figures."""
    from server.core.ch import query_tag

    out, times, tag = None, [], ""
    for i in range(RUNS + 1):
        tag = f"doc-scale-{uuid.uuid4().hex}"
        with query_tag(tag):
            started = time.perf_counter()
            out = await run()
            if i:
                times.append(time.perf_counter() - started)
    statements = _logged(ch, tag)
    median = statistics.median(times)
    print(
        f"\n{name}: median {median * 1000:.0f} ms ({', '.join(f'{t * 1000:.0f}' for t in times)})"
    )
    for s in statements:
        print(
            f"  {s['ms']:>6} ms  rows {s['read_rows']:>10,}  bytes {s['read_bytes']:>13,}  "
            f"memory {s['memory_usage']:>12,}  {s['query']}"
        )
    return out, median, statements


async def _checks(org: str, ns: str, **kw: Any) -> Any:
    """One report as knowledge.inspect asks for it: the namespace's withheld copies read
    once, and the repositories' mark namespaces read once."""
    from server.knowledge.app import copy_freshness, marks_read
    from server.knowledge.app.document_checks import SOURCE_OP, run_checks

    withheld = await copy_freshness.withheld(org, [ns])

    async def hides(source_uri: str) -> bool:
        return withheld.hides(ns, source_uri)

    marks = marks_read.MarkNamespaces(org, op=SOURCE_OP)
    return await run_checks(org, ns, hides=hides, mark_namespaces=marks, **kw)


def _count(out: Any, code: str) -> int:
    (finding,) = [f for f in out.findings if f.code == code]
    return int(finding.count)


async def test_the_document_checks_stay_in_their_budgets_at_scale(
    ch_client: Any, scaled: dict[str, Any]
) -> None:
    from server.settings import settings

    org, ns = scaled["org"], scaled["ns"]
    times = settings.latency_budget_multiplier

    async def default() -> Any:
        return await _checks(org, ns, codes=check_rules.CODES, sample_limit=20)

    out, median, statements = await _timed(ch_client, "default report", default)
    assert out.rules_skipped == {} and set(out.rules_run) == set(check_rules.CODES)
    # 25 pairs repeat embeddings among the embedded documents, 50 repeat a text among all
    # (3 of them both); the License text is boilerplate and not counted
    assert _count(out, "near_duplicate_sections") == 50 + 100 - 6
    assert _count(out, "document_link_broken") == DOCUMENTS // 500
    assert _count(out, "document_over_budget") == _count(out, "section_over_budget") == 50
    assert median <= DEFAULT_BUDGET_S * times, median
    assert max(s["memory_usage"] for s in statements) <= STATEMENT_MEMORY

    _embed(ch_client, scaled, INLINE_DOCUMENTS, FULL_DOCUMENTS)

    async def finding() -> Any:
        return await _checks(
            org, ns, codes=["near_duplicate_sections"], sample_limit=100, full=True
        )

    out, median, statements = await _timed(ch_client, "finding at 20,000 sections", finding)
    assert out.rules_skipped == {} and out.skipped == []
    assert _count(out, "near_duplicate_sections") == 200 + 100 - 20
    assert median <= FINDING_BUDGET_S * times, median
    assert max(s["memory_usage"] for s in statements) <= STATEMENT_MEMORY

    tracemalloc.start()
    try:
        await finding()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    print(f"finding at 20,000 sections: peak allocations {peak:,} bytes")
    assert peak <= PEAK_BYTES, peak
