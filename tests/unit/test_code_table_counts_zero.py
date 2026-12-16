"""A published `table_counts` row of all zeros is not an answer: it was computed before
the namespace held a row (a new index read at creation), and nothing republishes it for a
namespace no writer moves, so `code.repos` and `code.index_status` showed a ready entry
with no chunks. A reader scans again and publishes the real counts
(server/code/store/index/status.py)."""

from __future__ import annotations

import asyncio
import json

from server.code.store.index import status as code_status
from tests.unit.test_code_table_counts_cache import _repo

ZEROS = json.dumps(
    {
        "code_files": 0,
        "code_symbols": 0,
        "code_edges": 0,
        "code_pr_history": 0,
        "code_summaries": 0,
        "code_context_packs": 0,
        "code_chunks": 0,
        "code_chunks_embedded": 0,
        "code_chunks_embeddable": 0,
    }
)


def setup_function() -> None:
    code_status._COUNTS_CACHE.clear()


def test_a_row_of_zeros_is_scanned_again_and_replaced() -> None:
    repo, ch = _repo(ZEROS)
    counts = asyncio.run(repo.table_counts("o", "ns", fingerprint="h1"))
    assert ch.calls == 7, "the zero row was not served"
    assert counts["code_files"] == 7
    assert json.loads(ch.shared or "{}")["code_files"] == 7, "the real counts are published"


def test_a_row_with_counts_is_still_served_without_a_scan() -> None:
    repo, ch = _repo(json.dumps({"code_files": 3, "code_chunks": 9}))
    counts = asyncio.run(repo.table_counts("o", "ns", fingerprint="h1"))
    assert ch.calls == 0 and counts == {"code_files": 3, "code_chunks": 9}


def test_a_batched_state_entry_of_zeros_is_scanned_again() -> None:
    repo, ch = _repo()
    entry = {"value": ZEROS}
    counts = asyncio.run(repo.table_counts("o", "ns", fingerprint="h1", shared_state=entry))  # type: ignore[arg-type]
    assert ch.calls == 7 and counts["code_files"] == 7
