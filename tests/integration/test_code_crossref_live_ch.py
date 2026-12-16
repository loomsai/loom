"""The crossref pass over stored chunks writes the same test map whichever way it reads them."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest

from server.code.domain.extract.crossref import run_crossref_pass
from server.code.store.index import CodeRepo
from server.core.ch import get_client
from server.settings import settings
from tests.integration._resources import unique_org

_COLUMNS = [
    "org",
    "namespace",
    "embedding_model",
    "path",
    "chunk_id",
    "kind",
    "scope",
    "start_line",
    "end_line",
    "content",
    "embedding",
    "version",
    "tombstoned_at",
]

_ARRAY_JOIN = (
    "factory.registerFunction<FunctionArrayJoin>(documentation);\n"
    'static constexpr auto name = "arrayJoin";\n'
)
_TO_STRING = 'static constexpr auto name = "toString";\n'
_SETTINGS = (
    'DECLARE(UInt64, max_threads, 0, "Threads.", 0)\n'
    'DECLARE_WITH_ALIAS(Bool, allow_experimental_analyzer, true, "Analyzer.", 0, enable_analyzer)\n'
)
_STORAGE = 'factory.registerStorage("Log", create);\n'
_RETIRED = 'static constexpr auto name = "retiredFunc";\n'
_OTHER_NS = 'static constexpr auto name = "elsewhereFunc";\n'

_TESTS = {
    "tests/queries/0_stateless/01_a.sql": "SELECT arrayJoin([1]), toString(1) SETTINGS max_threads = 2;\n",
    "tests/queries/0_stateless/02_b.sh": (
        '$CLICKHOUSE_CLIENT -q "SET enable_analyzer = 1; SELECT toString(2), retiredFunc(1), '
        'elsewhereFunc(1)"\n'
    ),
    "tests/integration/test_x/test.py": 'node.query("SELECT arrayJoin([1]), Log(2)")\n',
    "tests/performance/p.xml": "<query>SET max_threads = 1</query>\n",
    "src/not_a_test.cpp": "SET max_threads = 1; arrayJoin(1);\n",
}


def _row(
    org: str,
    ns: str,
    path: str,
    content: str,
    *,
    chunk_id: uuid.UUID | None = None,
    version: int = 1,
    tombstoned_at: dt.datetime | None = None,
) -> list[Any]:
    return [
        org,
        ns,
        "m",
        path,
        chunk_id or uuid.uuid4(),
        "function",
        "scope",
        1,
        1 + content.count("\n"),
        content,
        [0.0] * settings.embedding_dim,
        version,
        tombstoned_at,
    ]


@pytest.mark.asyncio
async def test_crossref_answers_over_stored_chunks(ch_client: Any) -> None:
    org, ns, other_ns = unique_org("crossref-live"), "xref", "xref-other"
    retired = uuid.uuid4()
    rows = [
        _row(org, ns, "src/Functions/array/arrayJoin.cpp", _ARRAY_JOIN),
        _row(org, ns, "src/Functions/toString.cpp", _TO_STRING),
        _row(org, ns, "src/Core/Settings.cpp", _SETTINGS),
        _row(org, ns, "src/Storages/StorageLog.cpp", _STORAGE),
        # a chunk whose newest version is tombstoned reads as gone
        _row(org, ns, "src/Functions/retired.cpp", _RETIRED, chunk_id=retired, version=1),
        _row(
            org,
            ns,
            "src/Functions/retired.cpp",
            _RETIRED,
            chunk_id=retired,
            version=2,
            tombstoned_at=dt.datetime(2026, 1, 1),
        ),
        # another namespace's registration and test never reach this namespace's map
        _row(org, other_ns, "src/Functions/elsewhere.cpp", _OTHER_NS),
        _row(org, other_ns, "tests/queries/0_stateless/03_c.sql", "SELECT elsewhereFunc(1);\n"),
    ]
    rows += [_row(org, ns, path, text) for path, text in _TESTS.items()]
    ch_client.insert("loom.code_chunks", rows, column_names=_COLUMNS)

    await get_client().connect()
    repo = CodeRepo()
    res = await run_crossref_pass(repo, org, ns)

    got = {
        (r["src_path"], r["test_path"]): (
            r["method"],
            round(float(r["confidence"]), 3),
            r["evidence"],
        )
        for r in await get_client().query_all(
            """
            SELECT src_path, test_path, method, confidence, evidence
            FROM loom.code_test_map FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL
            """,
            {"org": org, "ns": ns},
        )
    }
    assert got == EXPECTED
    assert (res.registrations, res.test_files_linked, res.rows_written) == RESULT
    assert res.skipped_high_df == []


# What the pass wrote when it read the chunks inside the domain module; the reader that
# replaced those reads answers the same.
EXPECTED: dict[tuple[str, str], tuple[str, float, str]] = {
    ("src/Core/Settings.cpp", "tests/performance/p.xml"): (
        "content_reference",
        0.692,
        "max_threads",
    ),
    ("src/Core/Settings.cpp", "tests/queries/0_stateless/01_a.sql"): (
        "content_reference",
        0.692,
        "max_threads",
    ),
    ("src/Core/Settings.cpp", "tests/queries/0_stateless/02_b.sh"): (
        "content_reference",
        0.9,
        "enable_analyzer",
    ),
    ("src/Functions/array/arrayJoin.cpp", "tests/integration/test_x/test.py"): (
        "content_reference",
        0.692,
        "arrayJoin",
    ),
    ("src/Functions/array/arrayJoin.cpp", "tests/queries/0_stateless/01_a.sql"): (
        "content_reference",
        0.692,
        "arrayJoin",
    ),
    ("src/Functions/toString.cpp", "tests/queries/0_stateless/01_a.sql"): (
        "content_reference",
        0.692,
        "toString",
    ),
    ("src/Functions/toString.cpp", "tests/queries/0_stateless/02_b.sh"): (
        "content_reference",
        0.692,
        "toString",
    ),
    ("src/Storages/StorageLog.cpp", "tests/integration/test_x/test.py"): (
        "content_reference",
        0.9,
        "Log",
    ),
}
# registrations, test files linked, rows written
RESULT = (6, 4, 8)
