"""Measured coverage: the test map's `coverage` rows and `loom.code_coverage_files`.

An import writes one test-map row per (source file, test) a run's per-test line
coverage ties together and one `code_coverage_files` row per source file with
the lines any test executed; the coverage claim reads both back.
"""

from __future__ import annotations

from typing import Any

from server.code.store.index.base import CodeRepoBase
from server.code.store.index.sql import _batched

# `coverage_rows_for` reads coverage rows for at most this many paths.
COVERAGE_ROW_PATHS = 50


class CoverageMixin(CodeRepoBase):
    async def live_coverage_files(self, org: str, ns: str) -> set[str]:
        """Every live `code_coverage_files` path of the namespace."""
        rows = await self._ch.query_all(
            """
            SELECT path FROM loom.code_coverage_files FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL
            """,
            {"org": org, "ns": ns},
        )
        return {str(r["path"]) for r in rows}

    async def coverage_rows_for(
        self, org: str, ns: str, paths: list[str], *, limit: int = 2000
    ) -> tuple[list[dict[str, Any]], bool]:
        """Return the most specific coverage rows first and whether a read bound was reached.

        The result can be incomplete when there are more than `COVERAGE_ROW_PATHS` paths
        or when the query returns `limit` rows.
        """
        if not paths:
            return [], False
        rows = await self._ch.query_all(
            """
            SELECT src_path, test_path, confidence, evidence
            FROM loom.code_test_map FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND src_path IN {paths:Array(String)} AND method = 'coverage'
              AND tombstoned_at IS NULL
            ORDER BY confidence DESC, src_path, test_path
            LIMIT {limit:UInt32}
            """,
            {"org": org, "ns": ns, "paths": paths[:COVERAGE_ROW_PATHS], "limit": limit},
        )
        return rows, len(paths) > COVERAGE_ROW_PATHS or len(rows) >= limit

    async def coverage_files_for(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, dict[str, Any]]:
        """path -> its live `code_coverage_files` row (commit, run time, the
        executed ranges as JSON, the test count), for `paths` batched by 200."""
        out: dict[str, dict[str, Any]] = {}
        for batch in _batched(list(dict.fromkeys(p for p in paths if p)), 200):
            rows = await self._ch.query_all(
                """
                SELECT path, commit_sha, run_at, lines, tests
                FROM loom.code_coverage_files FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path IN {paths:Array(String)} AND tombstoned_at IS NULL
                """,
                {"org": org, "ns": ns, "paths": batch},
            )
            for r in rows:
                out[str(r["path"])] = dict(r)
        return out
