"""`code.calibrate` reads its documented units and its pool from real ClickHouse rows."""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from typing import Any

import pytest

from server.code.store.index import CodeRepo
from server.core.ch import get_client
from server.settings import settings
from tests.integration._resources import unique_org

_SYMBOL_COLUMNS = [
    "org",
    "namespace",
    "tier",
    "qualified_name",
    "symbol_id",
    "name",
    "kind",
    "path",
    "doc_comment",
    "tombstoned_at",
]
_CHUNK_COLUMNS = [
    "org",
    "namespace",
    "embedding_model",
    "path",
    "chunk_id",
    "kind",
    "start_line",
    "end_line",
    "content",
    "context_text",
    "symbol_ids",
    "embedding",
    "embedding_dim",
    "tombstoned_at",
]


def _symbol(
    org: str, ns: str, symbol_id: str, doc: str, *, tier: str = "treesitter", path: str = "a/x.py"
) -> list[Any]:
    return [org, ns, tier, f"mod.{symbol_id}", symbol_id, symbol_id, "function", path, doc, None]


def _chunk(
    org: str,
    ns: str,
    path: str,
    start: int,
    text: str,
    symbol_ids: list[str],
    *,
    tombstoned_at: dt.datetime | None = None,
    kind: str = "function",
    embedded: bool = True,
) -> list[Any]:
    dim = settings.embedding_dim
    return [
        org,
        ns,
        "m",
        path,
        uuid.uuid4(),
        kind,
        start,
        start + 9,
        text,
        text,
        symbol_ids,
        [0.5] * dim,
        dim if embedded else 0,
        tombstoned_at,
    ]


@pytest.mark.asyncio
async def test_calibration_units_read_documented_functions_from_real_rows(
    ch_client: Any,
) -> None:
    org, ns = unique_org("calib-units"), "units"
    ch_client.insert(
        "loom.code_symbols",
        [
            _symbol(org, ns, "sum_rows", "Sum each row."),
            _symbol(org, ns, "merge_parts", "Merge two parts."),
            _symbol(org, ns, "bare", ""),
            # another tier's row under the same id must not change the drawn doc
            _symbol(org, ns, "bare", "A doc only the SCIP tier carries.", tier="scip"),
            # documented, but with no embedded function chunk
            _symbol(org, ns, "outline", "Draw the outline of each class."),
            _symbol(org, ns, "stub", "Return the value of the stub."),
            # a test function is never a probe, so it must not use up the read's limit
            _symbol(org, ns, "check_sums", "Check that each row sums.", path="tests/test_sum.py"),
            _symbol(
                org, ns, "check_merge", "Check that two parts merge.", path="pkg/test_merge.py"
            ),
        ],
        column_names=_SYMBOL_COLUMNS,
    )
    ch_client.insert(
        "loom.code_chunks",
        [
            _chunk(org, ns, "a/sum.py", 1, "sum head", ["sum_rows"]),
            # A header split across pieces can share its start line with a continuation.
            _chunk(org, ns, "a/sum.py", 1, "# … continued from sum head\nsum tail", ["sum_rows"]),
            _chunk(org, ns, "a/sum.py", 80, "# … continued from sum head\nsum last", ["sum_rows"]),
            _chunk(org, ns, "a/merge.py", 1, "merge", ["merge_parts"]),
            _chunk(org, ns, "a/bare.py", 1, "bare", ["bare"]),
            # a nested function's chunk belongs to its own symbol, not to the documented outer one
            _chunk(org, ns, "a/nested.py", 1, "nested", ["bare", "merge_parts"]),
            _chunk(org, ns, "a/klass.py", 1, "klass", ["outline"], kind="class_skeleton"),
            _chunk(org, ns, "a/stub.py", 1, "stub", ["stub"], embedded=False),
            # A continuation is eligible as a distractor even when its opening piece
            # has no embedding and yields no positive.
            _chunk(org, ns, "a/stub.py", 1, "# … continued from stub\nstub tail", ["stub"]),
            _chunk(org, ns, "tests/test_sum.py", 1, "check", ["check_sums"]),
            _chunk(org, ns, "pkg/test_merge.py", 1, "check merge", ["check_merge"]),
            _chunk(
                org,
                ns,
                "a/gone.py",
                1,
                "gone",
                ["merge_parts"],
                tombstoned_at=dt.datetime(2026, 1, 1),
            ),
        ],
        column_names=_CHUNK_COLUMNS,
    )

    await get_client().connect()
    units = await CodeRepo().calibration_units(org, ns, "m", limit=10)
    pool = await CodeRepo().calibration_pool(org, ns, "m", limit=10)

    assert sorted((u["path"], u["context_text"], u["doc"], u["name"]) for u in units) == [
        ("a/merge.py", "merge", "Merge two parts.", "merge_parts"),
        ("a/sum.py", "sum head", "Sum each row.", "sum_rows"),
    ]
    assert sorted(p["path"] for p in pool) == [
        "a/bare.py",
        "a/merge.py",
        "a/nested.py",
        "a/stub.py",
        "a/sum.py",
        "a/sum.py",
        "a/sum.py",
        "pkg/test_merge.py",
        "tests/test_sum.py",
    ]


@pytest.mark.asyncio
async def test_a_chunks_doc_rows_round_trip_through_the_ingest_write(ch_client: Any) -> None:
    """Ingest's chunk row, written as ingest writes it, reads back field for field, and
    `code.calibrate`'s read returns its doc rows."""
    from server.code.app.index.ingest_chunks import chunk_row

    org, ns = unique_org("calib-doc-rows"), "rows"
    ch_client.insert(
        "loom.code_symbols",
        [_symbol(org, ns, "weigh", "Weigh each bucket.", path="a/weigh.py")],
        column_names=_SYMBOL_COLUMNS,
    )
    dim = settings.embedding_dim
    content = 'def weigh():\n    """Weigh each bucket."""\n    return 1\n'
    row = chunk_row(
        org,
        ns,
        "m",
        "a/weigh.py",
        chunk_id=str(uuid.uuid4()),
        scope="weigh",
        kind="function",
        start_line=1,
        end_line=3,
        content=content,
        content_hash=hashlib.sha256(content.encode()).hexdigest(),
        context_text=f"a/weigh.py\n---\n{content}",
        context_description="",
        context_source="structural",
        lexemes="weigh",
        symbol_ids=["weigh"],
        doc_lines=[2],
        vector=[0.5] * dim,
        embed_error="",
        unembedded=False,
        indexed_commit="c" * 40,
    )
    await get_client().connect()
    await CodeRepo().insert_rows("code_chunks", [row])

    (stored,) = ch_client.query(
        "SELECT * FROM loom.code_chunks WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": ns},
    ).named_results()
    for key, want in row.items():
        got = stored[key]
        if isinstance(got, uuid.UUID):
            got = str(got)
        if isinstance(got, bytes):  # FixedString
            got = got.decode()
        if isinstance(want, dt.datetime):
            assert abs(got.replace(tzinfo=None) - want.replace(tzinfo=None)) < dt.timedelta(
                seconds=1
            ), key
            continue
        assert got == want, key
    units = await CodeRepo().calibration_units(org, ns, "m", limit=10)
    assert [(u["path"], u["doc_lines"]) for u in units] == [("a/weigh.py", (2,))]
