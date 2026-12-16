"""The reads only code.diagram makes: a scope's directory tree from `code_files`, and the
live call edges out of it from `code_edges` with each callee's defining path."""

from __future__ import annotations

from typing import Any

from server.code.store.index.base import CodeRepoBase

# A path's directories under `base`, cut to `depth` levels: '' for a file in `base` itself.
_KEY = """arrayStringConcat(
    arraySlice({parts}, 1, least(toUInt64({{depth:UInt8}}), length({parts}) - 1)), '/'
)"""
_PARTS = "splitByChar('/', substring(path, length({base:String}) + 1))"


class DiagramReadsMixin(CodeRepoBase):
    """The module diagram's tree and call edges."""

    async def module_tree(
        self,
        org: str,
        ns: str,
        *,
        prefix: str,
        base: str,
        depth: int,
        indexed: tuple[str, ...],
        limit: int,
    ) -> list[dict[str, Any]]:
        """One row per directory key under `base` (`key`, `files`) of the live indexed
        files under `prefix` and under one of `indexed` (the repository's path prefixes;
        none reads every path), the most files first and at most `limit`, so a cut read
        keeps the directories the diagram's fold keeps. Each row also carries
        `scope_files`, every such file, and `keys_total`, every key, so a caller sees a
        cut read. `base` is a byte prefix of every path read, so the key's `substring` is
        exact."""
        return await self._ch.query_all(
            f"""
            SELECT key, files,
                   sum(files) OVER () AS scope_files,
                   count() OVER () AS keys_total
            FROM (
                SELECT {_KEY.format(parts=_PARTS)} AS key, count() AS files
                FROM loom.code_files FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND startsWith(path, {{prefix:String}})
                  AND tombstoned_at IS NULL
                  AND lang != 'reference'
                  AND (empty({{indexed:Array(String)}})
                       OR arrayExists(p -> startsWith(path, p), {{indexed:Array(String)}}))
                GROUP BY key
            )
            ORDER BY files DESC, key
            LIMIT {{limit:UInt32}}
            """,
            {
                "org": org,
                "ns": ns,
                "prefix": prefix,
                "base": base,
                "depth": depth,
                "indexed": list(indexed),
                "limit": limit,
            },
        )

    async def module_call_edges(
        self, org: str, ns: str, *, prefix: str, base: str, depth: int, limit: int
    ) -> list[dict[str, Any]]:
        """(src_key, to_symbol_id) -> sites, top_confidence, compiler_seen over the live
        call edges whose call site is under `prefix`, the most sites first and at most
        `limit`. `src_key` is the site's directory key as `module_tree` cuts it. A site
        both tiers record counts once."""
        scope = "AND startsWith(path, {prefix:String})" if prefix else ""
        return await self._ch.query_all(
            f"""
            SELECT src_key, to_symbol_id,
                   uniqExact(path, line) AS sites,
                   max(conf) AS top_confidence,
                   max(by_compiler) AS compiler_seen
            FROM (
                SELECT path, line, to_symbol_id,
                       argMax(confidence, version) AS conf,
                       tier = 'scip' AS by_compiler,
                       {_PARTS} AS src_parts,
                       {_KEY.format(parts="src_parts")} AS src_key
                FROM loom.code_edges
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND edge_kind = 'calls'
                  {scope}
                GROUP BY tier, to_symbol_id, edge_kind, from_symbol_id, path, line
                HAVING argMax(tombstoned_at IS NULL, version) = 1
            )
            GROUP BY src_key, to_symbol_id
            ORDER BY sites DESC, src_key, to_symbol_id
            LIMIT {{limit:UInt32}}
            """,
            {
                "org": org,
                "ns": ns,
                "prefix": prefix,
                "base": base,
                "depth": depth,
                "limit": limit,
            },
        )

    async def callee_paths(self, org: str, ns: str, *, prefix: str, limit: int) -> dict[str, str]:
        """{symbol_id: its live defining path} for the callees of the call edges whose call
        site is under `prefix`, at most `limit` of them and any when cut, the first path in
        sort order for an id two files share (a header and its source). The callees are an
        IN subquery, so the namespace's symbols are read once: `code_symbols` is sorted by
        name, so a bound list of ids would read most of the namespace once per statement.
        Independent of `module_call_edges`, so the two run together."""
        scope = "AND startsWith(path, {prefix:String})" if prefix else ""
        rows = await self._ch.query_all(
            f"""
            SELECT symbol_id, min(def_path) AS callee_path
            FROM (
                SELECT symbol_id, argMax(path, version) AS def_path
                FROM loom.code_symbols
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND symbol_id IN (
                      SELECT to_symbol_id
                      FROM loom.code_edges
                      WHERE org = {{org:String}} AND namespace = {{ns:String}}
                        AND edge_kind = 'calls'
                        {scope}
                  )
                GROUP BY tier, qualified_name, symbol_id
                HAVING argMax(tombstoned_at IS NULL, version) = 1
            )
            GROUP BY symbol_id
            LIMIT {{limit:UInt32}}
            """,
            {"org": org, "ns": ns, "prefix": prefix, "limit": limit},
        )
        return {str(r["symbol_id"]): str(r["callee_path"]) for r in rows}
