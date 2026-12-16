"""What the cross-reference pass reads from stored chunks and writes to the test map.

The pass (`server/code/domain/extract/crossref.py`) holds the registration and
token patterns, the document-frequency damping and the row shaping; the statements
that find a registration in a C++ chunk or a call in a test chunk live here, so the
domain module does no I/O and a change to where chunk content is read leaves it
alone.
"""

from __future__ import annotations

from typing import Any

from server.code.domain.extract.crossref import CrossrefLink
from server.code.store.index.base import CodeRepoBase
from server.code.store.index.rows import build_row


class CrossrefMixin(CodeRepoBase):
    async def crossref_registrations(
        self,
        org: str,
        ns: str,
        *,
        registration_re: str,
        name_const_re: str,
        settings_decl_re: str,
        settings_alias_re: str,
        min_len: int,
    ) -> list[dict[str, Any]]:
        """`name`, `path` for every registered name of the namespace's live chunks: the
        registration call sites under `src/`, the name constants of the function,
        aggregate and table-function registries, and the Settings declarations (and
        their aliases). A name registered in several files comes back once, with any
        one of them."""
        return await self._ch.query_all(
            """
            SELECT name, any(path) AS path
            FROM (
                SELECT arrayJoin(extractAllGroups(content, {reg_re:String}))[1] AS name, path
                FROM loom.code_chunks FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path LIKE 'src/%' AND tombstoned_at IS NULL
                  AND match(content, 'register')
                UNION ALL
                SELECT arrayJoin(extractAllGroups(content, {name_re:String}))[1] AS name, path
                FROM loom.code_chunks FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND multiMatchAny(path, ['^src/Functions/',
                                           '^src/AggregateFunctions/',
                                           '^src/TableFunctions/'])
                  AND tombstoned_at IS NULL
                  AND match(content, 'constexpr auto name')
                UNION ALL
                SELECT arrayJoin(extractAllGroups(content, {decl_re:String}))[1] AS name, path
                FROM loom.code_chunks FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path LIKE 'src/Core/%Settings%' AND tombstoned_at IS NULL
                UNION ALL
                SELECT arrayJoin(extractAllGroups(content, {alias_re:String}))[1] AS name, path
                FROM loom.code_chunks FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path LIKE 'src/Core/%Settings%' AND tombstoned_at IS NULL
            )
            WHERE length(name) >= {min_len:UInt8}
            GROUP BY name
            """,
            {
                "org": org,
                "ns": ns,
                "min_len": min_len,
                "reg_re": registration_re,
                "name_re": name_const_re,
                "decl_re": settings_decl_re,
                "alias_re": settings_alias_re,
            },
        )

    async def crossref_test_uses(
        self,
        org: str,
        ns: str,
        names: list[str],
        *,
        call_re: str,
        setting_re: str,
    ) -> list[dict[str, Any]]:
        """`test_path`, `names` for every test file of the namespace that calls one of
        `names` (`name(` under `tests/queries/` and `tests/integration/`) or sets it
        (`SET`/`SETTINGS name` under `tests/`), the names the file uses, at most 1000."""
        return await self._ch.query_all(
            """
            SELECT path AS test_path, groupUniqArray(1000)(name) AS names
            FROM (
                SELECT path, arrayJoin(extractAllGroups(content, {call_re:String}))[1] AS name
                FROM loom.code_chunks FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND (path LIKE 'tests/queries/%' OR path LIKE 'tests/integration/%')
                  AND tombstoned_at IS NULL
                UNION ALL
                SELECT path, arrayJoin(extractAllGroups(content, {set_re:String}))[1] AS name
                FROM loom.code_chunks FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path LIKE 'tests/%' AND tombstoned_at IS NULL
            )
            WHERE name IN {names:Array(String)}
            GROUP BY path
            """,
            {"org": org, "ns": ns, "names": names, "call_re": call_re, "set_re": setting_re},
        )

    async def write_crossref_links(self, org: str, ns: str, links: list[CrossrefLink]) -> None:
        """One `content_reference` test-map row per link."""
        rows = [
            build_row(
                "code_test_map",
                org=org,
                namespace=ns,
                src_path=link.src_path,
                method="content_reference",
                test_path=link.test_path,
                confidence=link.confidence,
                evidence=link.evidence,
            )
            for link in links
        ]
        for start in range(0, len(rows), 5000):
            await self.insert_rows("code_test_map", rows[start : start + 5000])
