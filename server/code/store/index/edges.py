"""Reads over loom.code_edges, loom.code_call_sites_unresolved and
loom.code_caller_guards: call edges in both directions, declined call
sites, caller guards, caller counts, the test files calling a set of
definitions and include edges.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.code.domain.index.test_conventions import TEST_PAYLOAD_PATH_PATTERN
from server.code.domain.index.test_gate import TEST_PATH_PATTERN
from server.code.store.index.base import CodeRepoBase
from server.code.store.index.sql import _batched

# The shape of a registration function's bare name, as the statement in
# `caller_counts` applies it; one source of truth with the
# Python predicate in server/code/domain/extract/registration.py.
REGISTRAR_NAME_RE = r"^(REGISTER_[A-Z0-9_]+|register[A-Z]\w*)$"

# not a setting: the ids one caller_counts statement binds; callers batch past it
CALLER_COUNT_IDS_MAX = 800
# not a setting: the ids one use_counts statement binds, CALLER_COUNT_IDS_MAX's size for
# the same reason; callers batch past it
USE_COUNT_IDS_MAX = 800
# not a setting: how long one use_counts statement may run
USE_COUNT_READ_S = 10
# The edges by which one definition uses another: the use edges a rename reads
# (`rename/index_reads.py`) and `inherits`, without `fixture_use`, a test's own edge.
_USE_EDGE_KINDS = ("calls", "uses_type", "inherits", "reads", "writes")

# not a setting: the classes one `inherits_written_since` page returns
INHERITS_WRITTEN_PAGE = 100_000

# Callers batch past the cap, or report the ids left out.
# not a setting: the symbol ids one `edges_for_symbols` or `call_edges_among` statement binds
EDGE_READ_IDS_MAX = 500

# `edges_for_symbols(own_first=True)`: the edge's target has a definition row in the
# namespace. Only the compiler tier writes edges to names the index does not define, so
# only its targets are looked up: they come from the `by_from` projection for the
# statement's own sources (`tier` is the key column ahead of the source id there), and
# the id table sorts by (org, namespace, symbol_id). A parser edge is `own` unread.
_OWN_TARGET_SQL = """(tier != 'scip' OR to_symbol_id IN (
                       SELECT symbol_id FROM loom.code_symbol_ids
                       WHERE org = {org:String} AND namespace = {ns:String}
                         AND symbol_id IN (
                             SELECT to_symbol_id FROM loom.code_edges
                             WHERE org = {org:String} AND namespace = {ns:String}
                               AND tier = 'scip'
                               AND from_symbol_id IN {ids:Array(String)}
                               AND edge_kind IN {kinds:Array(String)})))"""


class EdgesMixin(CodeRepoBase):
    """Call edges, declined call sites and caller guards."""

    async def live_edges_for_path(
        self, org: str, ns: str, path: str, tier: str
    ) -> list[dict[str, Any]]:
        """Live edge rows at call-site granularity for one source path.
        No FINAL: the newest version per full key wins via argMax, and
        tombstoned keys are dropped in HAVING (RMT merges are only an
        optimization here, not a correctness dependency)."""
        # NOTE: org/namespace are injected app-side below, NOT selected as
        # `{org:String} AS org` — that alias SHADOWS the table column in
        # WHERE (making the tenant filter const-true), so tombstones from
        # other namespaces with later versions would win the argMax and
        # hide live rows.
        rows = await self._ch.query_all(
            """
            SELECT
                tier, edge_kind, to_symbol_id, from_symbol_id, path, line,
                argMax(from_qualified_name, version) AS from_qualified_name,
                argMax(to_qualified_name, version) AS to_qualified_name,
                argMax(confidence, version) AS confidence,
                argMax(indexed_commit, version) AS indexed_commit,
                argMax(created_at, version) AS created_at,
                -- NOT `AS version`: aliasing the aggregate to the source
                -- column name makes the argMax() references resolve as
                -- aggregate-in-aggregate -> ILLEGAL_AGGREGATION (the same
                -- gotcha documented in memory/app/facts.py).
                max(version) AS max_version,
                argMax(tombstoned_at IS NULL, version) AS is_live
            FROM loom.code_edges
            WHERE org = {org:String} AND namespace = {ns:String}
              AND path = {path:String} AND tier = {tier:String}
            GROUP BY tier, edge_kind, to_symbol_id, from_symbol_id, path, line
            HAVING is_live = 1
            """,
            {"org": org, "ns": ns, "path": path, "tier": tier},
        )
        for r in rows:
            r["org"] = org
            r["namespace"] = ns
        return rows

    async def live_edges_for_paths(
        self, org: str, ns: str, paths: list[str], tier: str
    ) -> dict[str, list[dict[str, Any]]]:
        """`live_edges_for_path` for a round of paths in one statement per
        100: the same argMax/HAVING per full key, `path` in the GROUP BY, so
        each path's rows are exactly what its own read
        returns; routed back per path, every requested path present (an
        empty list for one with no live edge)."""
        out: dict[str, list[dict[str, Any]]] = {str(p): [] for p in paths}
        for batch in _batched(sorted(out), 100):
            rows = await self._ch.query_all(
                """
                SELECT
                    tier, edge_kind, to_symbol_id, from_symbol_id, path, line,
                    argMax(from_qualified_name, version) AS from_qualified_name,
                    argMax(to_qualified_name, version) AS to_qualified_name,
                    argMax(confidence, version) AS confidence,
                    argMax(indexed_commit, version) AS indexed_commit,
                    argMax(created_at, version) AS created_at,
                    max(version) AS max_version,
                    argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_edges
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path IN {paths:Array(String)} AND tier = {tier:String}
                GROUP BY tier, edge_kind, to_symbol_id, from_symbol_id, path, line
                HAVING is_live = 1
                """,
                {"org": org, "ns": ns, "paths": batch, "tier": tier},
            )
            for r in rows:
                r["org"] = org
                r["namespace"] = ns
                out.setdefault(str(r["path"]), []).append(r)
        return out

    async def member_edges_at_locations(
        self, org: str, ns: str, sites: list[tuple[str, int]], member: str
    ) -> list[dict[str, Any]]:
        """Verified candidates for a named member at exact source locations."""
        out: list[dict[str, Any]] = []
        for batch in _batched(sites, 200):
            rows = await self._ch.query_all(
                """
                SELECT tier, to_symbol_id, from_symbol_id, path, line, edge_kind,
                       argMax(from_qualified_name, version) AS from_qualified_name,
                       argMax(to_qualified_name, version) AS to_qualified_name,
                       argMax(indexed_commit, version) AS indexed_commit,
                       argMax(confidence, version) AS confidence,
                       argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_edges
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path IN {paths:Array(String)}
                  AND (path, line) IN {sites:Array(Tuple(String, UInt32))}
                  AND ((tier = 'scip' AND edge_kind = 'calls')
                       OR (tier = 'treesitter' AND edge_kind = 'reads'))
                GROUP BY tier, edge_kind, to_symbol_id, from_symbol_id, path, line
                HAVING is_live = 1 AND confidence >= toFloat32(0.8)
                  AND endsWith(to_qualified_name, {suffix:String})
                LIMIT 501
                """,
                {
                    "org": org,
                    "ns": ns,
                    "paths": sorted({path for path, _ in batch}),
                    "sites": batch,
                    "suffix": f"::{member}",
                },
            )
            if len(rows) == 501:
                return []  # Incomplete candidates cannot establish a unique definition.
            out.extend(rows)
        return out

    async def live_call_misses_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """`live_call_misses_for_path` for a round of paths in one statement
        per 100. `callee_name` leads the sort key, so a path read scans the
        namespace's slice whatever the path list holds (2.6 MB a statement);
        the round pays it once. Same argMax/HAVING per
        full key, `path` in the GROUP BY; every requested path present."""
        out: dict[str, list[dict[str, Any]]] = {str(p): [] for p in paths}
        for batch in _batched(sorted(out), 100):
            rows = await self._ch.query_all(
                """
                SELECT
                    callee_name, path, line, from_symbol_id,
                    argMax(from_qualified_name, version) AS from_qualified_name,
                    argMax(call_text, version) AS call_text,
                    argMax(disposition, version) AS disposition,
                    argMax(candidates, version) AS candidates,
                    argMax(indexed_commit, version) AS indexed_commit,
                    argMax(created_at, version) AS created_at,
                    max(version) AS max_version,
                    argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_call_sites_unresolved
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path IN {paths:Array(String)}
                GROUP BY callee_name, path, line, from_symbol_id
                HAVING is_live = 1
                """,
                {"org": org, "ns": ns, "paths": batch},
            )
            for r in rows:
                r["org"] = org
                r["namespace"] = ns
                out.setdefault(str(r["path"]), []).append(r)
        return out

    async def live_call_guards_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """`live_call_guards_for_path` for a round of paths in one statement
        per 100; same shape, `path` already in the key."""
        out: dict[str, list[dict[str, Any]]] = {str(p): [] for p in paths}
        for batch in _batched(sorted(out), 100):
            rows = await self._ch.query_all(
                """
                SELECT
                    from_symbol_id, path,
                    argMax(guards, version) AS guards,
                    argMax(guard_kinds, version) AS guard_kinds,
                    argMax(sites, version) AS sites,
                    argMax(site_callees, version) AS site_callees,
                    argMax(site_guards, version) AS site_guards,
                    argMax(indexed_commit, version) AS indexed_commit,
                    argMax(created_at, version) AS created_at,
                    argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_caller_guards
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path IN {paths:Array(String)}
                GROUP BY from_symbol_id, path
                HAVING is_live = 1
                """,
                {"org": org, "ns": ns, "paths": batch},
            )
            for r in rows:
                r["org"] = org
                r["namespace"] = ns
                out.setdefault(str(r["path"]), []).append(r)
        return out

    async def has_live_scip_override_edges(self, org: str, ns: str) -> bool:
        """Does the compiler tier hold at least one LIVE `overrides` edge in the namespace?
        Same argMax/HAVING liveness per edge key as the readers above: a namespace whose
        override edges were all tombstoned answers False. Stops at the first live key."""
        row = await self._ch.query_one(
            """
            SELECT 1 AS one FROM (
                SELECT argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_edges
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND edge_kind = 'overrides' AND tier = 'scip'
                GROUP BY tier, edge_kind, to_symbol_id, from_symbol_id, path, line
                HAVING is_live = 1
            )
            LIMIT 1
            """,
            {"org": org, "ns": ns},
        )
        return row is not None

    async def live_call_misses_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        """Live declined-call rows for one source path (same argMax/HAVING
        discipline as live_edges_for_path — see the note there)."""
        rows = await self._ch.query_all(
            """
            SELECT
                callee_name, path, line, from_symbol_id,
                argMax(from_qualified_name, version) AS from_qualified_name,
                argMax(call_text, version) AS call_text,
                argMax(disposition, version) AS disposition,
                argMax(candidates, version) AS candidates,
                argMax(indexed_commit, version) AS indexed_commit,
                argMax(created_at, version) AS created_at,
                max(version) AS max_version,
                argMax(tombstoned_at IS NULL, version) AS is_live
            FROM loom.code_call_sites_unresolved
            WHERE org = {org:String} AND namespace = {ns:String}
              AND path = {path:String}
            GROUP BY callee_name, path, line, from_symbol_id
            HAVING is_live = 1
            """,
            {"org": org, "ns": ns, "path": path},
        )
        for r in rows:
            r["org"] = org
            r["namespace"] = ns
        return rows

    async def live_call_guards_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        """Live caller-guard rows of one source path — the ingest diff's
        read, served by the path bloom index. Same liveness
        shape as the edge readers: argMax over version, tombstones dropped in
        HAVING; the arrays come back as the newest version's."""
        rows = await self._ch.query_all(
            """
            SELECT
                from_symbol_id, path,
                argMax(guards, version) AS guards,
                argMax(guard_kinds, version) AS guard_kinds,
                argMax(sites, version) AS sites,
                argMax(site_callees, version) AS site_callees,
                argMax(site_guards, version) AS site_guards,
                argMax(indexed_commit, version) AS indexed_commit,
                argMax(created_at, version) AS created_at,
                argMax(tombstoned_at IS NULL, version) AS is_live
            FROM loom.code_caller_guards
            WHERE org = {org:String} AND namespace = {ns:String}
              AND path = {path:String}
            GROUP BY from_symbol_id, path
            HAVING is_live = 1
            """,
            {"org": org, "ns": ns, "path": path},
        )
        for r in rows:
            r["org"] = org
            r["namespace"] = ns
        return rows

    async def call_guards_for_callers(
        self, org: str, ns: str, froms: list[str]
    ) -> list[dict[str, Any]]:
        """Live caller-guard rows of the callers of a call chain: a point
        read on the table's own key — (org, namespace,
        from_symbol_id) is its ORDER BY prefix — one statement for the whole
        chain (depth <= 4, so at most four callers). The caller keeps the
        sites it wants by (line, callee tag) — `call_guards.site_guards_of`."""
        if not froms:
            return []
        return await self._ch.query_all(
            """
            SELECT
                from_symbol_id, path,
                argMax(guards, version) AS guards,
                argMax(guard_kinds, version) AS guard_kinds,
                argMax(sites, version) AS sites,
                argMax(site_callees, version) AS site_callees,
                argMax(site_guards, version) AS site_guards,
                argMax(tombstoned_at IS NULL, version) AS is_live
            FROM loom.code_caller_guards
            WHERE org = {org:String} AND namespace = {ns:String}
              AND from_symbol_id IN {froms:Array(String)}
            GROUP BY from_symbol_id, path
            HAVING is_live = 1
            ORDER BY from_symbol_id, path
            LIMIT 200
            """,
            {"org": org, "ns": ns, "froms": sorted(set(froms))[:64]},
        )

    async def has_call_guards(self, org: str, ns: str) -> bool:
        """Does the namespace hold any caller-guard row at all? The positive
        control behind an "unguarded" hop: with the
        table empty for the namespace (the guard stage has not run there)
        a missing site means `unknown`, not "no condition". Keyed on the
        (org, namespace) prefix, LIMIT 1; tombstoned rows count as presence
        — the pass ran."""
        rows = await self._ch.query_all(
            """
            SELECT 1 AS present
            FROM loom.code_caller_guards
            WHERE org = {org:String} AND namespace = {ns:String}
            LIMIT 1
            """,
            {"org": org, "ns": ns},
        )
        return bool(rows)

    async def call_misses_for_names(
        self, org: str, ns: str, names: list[str]
    ) -> dict[str, dict[str, int]]:
        """bare callee name -> {'unresolved': n, 'ambiguous': n}: how many
        call sites named like this the fast tier declined to bind. What
        code.callers adds beside its count so the floor has a size."""
        if not names:
            return {}
        rows = await self._ch.query_all(
            """
            SELECT callee_name, disposition, count() AS n
            FROM loom.code_call_sites_unresolved FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND callee_name IN {names:Array(String)} AND tombstoned_at IS NULL
            GROUP BY callee_name, disposition
            """,
            {"org": org, "ns": ns, "names": names[:50]},
        )
        out: dict[str, dict[str, int]] = {}
        for r in rows:
            out.setdefault(str(r["callee_name"]), {})[str(r["disposition"])] = int(r["n"])
        return out

    async def live_call_misses_for_names(
        self,
        org: str,
        ns: str,
        names: list[str],
        *,
        limit: int = 2000,
        paths: list[str] | None = None,
        production_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Live declined-call rows whose bare callee is one of `names`, full
        mirrored columns (the closure repair tombstones some and the
        dependents set is the distinct paths of the rest).

        `callee_name` is the third sort-key column after the tenant pair, so
        an IN list of a few hundred names selects a few granules of the
        6-column key and reads them once; no FINAL, the same argMax/HAVING
        discipline as live_call_misses_for_path. An optional path list
        restricts that slice before limiting it. `limit` bounds a hub name
        (`parse`, `execute`) that thousands of sites declined — the rows
        beyond it are not lost, their paths re-resolve when the paths
        themselves change. `production_only` leaves out the test paths before the
        limit, as `edges_for_symbols` does."""
        if not names or paths == []:
            return []
        path_sql = "AND path IN {paths:Array(String)}" if paths is not None else ""
        if production_only:
            path_sql += " AND NOT match(path, {test_path_pattern:String})"
        rows = await self._ch.query_all(
            f"""
            SELECT
                callee_name, path, line, from_symbol_id,
                argMax(from_qualified_name, version) AS from_qualified_name,
                argMax(call_text, version) AS call_text,
                argMax(disposition, version) AS disposition,
                argMax(candidates, version) AS candidates,
                argMax(indexed_commit, version) AS indexed_commit,
                argMax(created_at, version) AS created_at,
                max(version) AS max_version,
                argMax(tombstoned_at IS NULL, version) AS is_live
            FROM loom.code_call_sites_unresolved
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND callee_name IN {{names:Array(String)}} {path_sql}
            GROUP BY callee_name, path, line, from_symbol_id
            HAVING is_live = 1
            ORDER BY callee_name, path, line, from_symbol_id
            LIMIT {{limit:UInt32}}
            """,
            {
                "org": org,
                "ns": ns,
                "names": names[:1000],
                "limit": int(limit),
                **({"paths": paths} if paths is not None else {}),
                **({"test_path_pattern": TEST_PATH_PATTERN} if production_only else {}),
            },
        )
        for r in rows:
            r["org"] = org
            r["namespace"] = ns
        return rows

    async def live_edges_to_symbols(
        self,
        org: str,
        ns: str,
        symbol_ids: list[str],
        *,
        tier: str = "treesitter",
        edge_kinds: list[str] | None = None,
        max_confidence: float | None = None,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        """Live edges INTO `symbol_ids` from any path — the reverse lookup the
        dependents set needs for a target this commit tombstoned or made
        ambiguous. (org, namespace, tier, to_symbol_id) is
        the sort-key prefix, so this is the same key read code.callers
        makes; `max_confidence` (compared in Float32, the column's type)
        keeps only the repo-wide name grade when asked."""
        if not symbol_ids:
            return []
        kinds = edge_kinds or ["calls"]
        conf_sql = "AND confidence <= {maxc:Float32}" if max_confidence is not None else ""
        rows = await self._ch.query_all(
            f"""
            SELECT tier, edge_kind, to_symbol_id, from_symbol_id, path, line,
                   argMax(to_qualified_name, version) AS to_qualified_name,
                   argMax(confidence, version) AS confidence,
                   argMax(tombstoned_at IS NULL, version) AS is_live
            FROM loom.code_edges
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND tier = {{tier:String}}
              AND to_symbol_id IN {{ids:Array(String)}}
              AND edge_kind IN {{kinds:Array(String)}}
            GROUP BY tier, edge_kind, to_symbol_id, from_symbol_id, path, line
            HAVING is_live = 1 {conf_sql}
            ORDER BY path, line
            LIMIT {{limit:UInt32}}
            """,
            {
                "org": org,
                "ns": ns,
                "tier": tier,
                "ids": symbol_ids[:1000],
                "kinds": kinds,
                "limit": int(limit),
                **({"maxc": float(max_confidence)} if max_confidence is not None else {}),
            },
        )
        return rows

    async def edges_for_symbols(
        self,
        org: str,
        ns: str,
        symbol_ids: list[str],
        *,
        direction: str,  # "callers" (match to_symbol_id) | "callees" (match from)
        edge_kinds: list[str] | None = None,
        limit: int = 200,
        min_confidence: float = 0.0,
        per_match: int | None = None,
        with_revision: bool = False,
        tests_only: bool = False,
        production_only: bool = False,
        caller_revision: str = "",
        sites_per_caller: int = 1,
        first_paths: Sequence[str] = (),
        own_first: bool = False,
        outside: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """One hop of live edges. Both tiers returned with tier marked; the
        service layer prefers scip edges per (from,to) pair.

        Both directions are key reads. Callers match `to_symbol_id`, the
        fourth column of the table's sort key; callees match `from_symbol_id`,
        the fourth column of the `by_from` projection, which
        the planner picks by itself because this statement has no
        FINAL (liveness is `argMax(version)` + HAVING). Keep it that way: a
        FINAL here, or a predicate on a column ahead of the symbol id, drops
        the callee read back to the bloom-filter scan (ten anchors: 307 MB
        against 80 MB on the projection).

        `per_match` caps the rows returned PER MATCHED SYMBOL (`LIMIT n BY
        <match_col>`), so a hub with thousands of callees cannot spend the
        whole `limit` on itself and starve the other anchors (a per-anchor k,
        typically 10). Ordering is applied before the cap, so the compiler
        tier and the higher confidences survive it. None keeps the flat LIMIT.

        The two qualified names close the ORDER BY: (tier, confidence, path,
        line) ties whenever one call site has several callees (`a(b())`),
        and a tied sort under LIMIT is decided by merge order, so two
        identical reads could serve different callee slices. The two symbol
        ids close it fully: template instantiations of one name at one call
        line tie on every column above, and which of them a `LIMIT n BY`
        keeps would otherwise depend on the statement's IN list, so a
        per-file and a per-round read could differ.

        Ordered compiler tier first, then by confidence, so when `limit`
        truncates, the parser tier's repo-wide name guesses (0.6) are what
        falls off — not the compiler's edges. `min_confidence` drops the
        weaker parser grades entirely (1.0 same-file unique, 0.8 enclosing-
        class method, 0.6 unique repo-wide name match; scip is always 1.0).
        On the ClickHouse repository about 12% of parser call edges sit at
        0.6, and those are where `parse`/`check`-style name collisions live;
        graph expansion that ignores edge confidence ranks worse.

        `tests_only` filters call-site paths before LIMIT so production callers
        cannot crowd out test examples. `caller_revision` reads live incoming
        edges at one revision and keeps up to `sites_per_caller` per caller ID.
        With `tests_only`, that read also excludes fixture and data paths.
        `production_only` is the inverse: the test paths are left out before LIMIT, so a
        read capped there was cut among production call sites. `outside` (exact,
        prefix) leaves out the call sites at the file `exact` or under `prefix` before
        LIMIT too: a module's callers from outside it. Both predicates are on `path`,
        which follows the symbol id in either key.

        `first_paths` are call-site paths ordered ahead of tier and confidence, so
        `limit` cuts the other paths' sites first: the test modules named after the
        definition's module, for the example read.

        `own_first` (callees) adds `own` to each row: 1 when the namespace holds a
        definition row for the target, and for every parser edge. The compiler tier
        writes an edge for every call it resolves, built-ins and libraries included,
        so a function's first rows by line are mostly those. `own` rows are ordered
        ahead within a tier, so `per_match` cuts the calls to names the index does
        not define first. The test reads the id table by key for the compiler targets
        of this read's own sources: about one granule of that table per target, none
        for a parser edge. It does not look at tombstones, so a deleted definition's
        id still counts.
        """
        if not symbol_ids:
            return []
        if tests_only and production_only:
            raise ValueError("tests_only and production_only exclude each other")
        if own_first and direction != "callees":
            raise ValueError("own_first reads callees")
        if outside and not outside[1]:
            raise ValueError("outside takes a prefix: nothing is outside the root")
        if caller_revision and (direction != "callers" or per_match or not with_revision):
            raise ValueError(
                "Revision-scoped caller reads require incoming revisioned edges without per_match"
            )
        match_col = "to_symbol_id" if direction == "callers" else "from_symbol_id"
        kinds = edge_kinds or ["calls"]
        per_match_sql = f"LIMIT {{per_match:UInt32}} BY {match_col}" if per_match else ""
        if caller_revision:
            per_match_sql = "LIMIT {caller_sites:UInt32} BY from_symbol_id"
        revision_sql = (
            ", toString(argMax(indexed_commit, version)) AS indexed_commit" if with_revision else ""
        )
        tests_sql = "AND match(path, {test_path_pattern:String})" if tests_only else ""
        if production_only:
            tests_sql = "AND NOT match(path, {test_path_pattern:String})"
        if tests_only and caller_revision:
            tests_sql += " AND NOT match(path, {payload_path_pattern:String})"
        if outside:
            tests_sql += (
                " AND NOT (path = {out_exact:String} OR startsWith(path, {out_prefix:String}))"
            )
        current_sql = "AND indexed_commit = {source_revision:String}" if caller_revision else ""
        first_sql = "has({first_paths:Array(String)}, path) DESC," if first_paths else ""
        own_sql = f", {_OWN_TARGET_SQL} AS own" if own_first else ""
        own_order_sql = "own DESC," if own_first else ""
        rows = await self._ch.query_all(
            f"""
            SELECT tier, edge_kind, to_symbol_id, from_symbol_id, path, line,
                   argMax(from_qualified_name, version) AS from_qualified_name,
                   argMax(to_qualified_name, version) AS to_qualified_name,
                   argMax(confidence, version) AS confidence,
                   argMax(tombstoned_at IS NULL, version) AS is_live{revision_sql}{own_sql}
            FROM loom.code_edges
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND {match_col} IN {{ids:Array(String)}}
              AND edge_kind IN {{kinds:Array(String)}}
              {tests_sql}
            GROUP BY tier, edge_kind, to_symbol_id, from_symbol_id, path, line
            HAVING is_live = 1 AND confidence >= {{minc:Float32}}
              {current_sql}
            ORDER BY {first_sql} tier DESC, {own_order_sql} confidence DESC, path, line,
                     to_qualified_name, from_qualified_name, to_symbol_id, from_symbol_id
            {per_match_sql}
            LIMIT {{limit:UInt32}}
            """,
            {
                "org": org,
                "ns": ns,
                "ids": symbol_ids[:EDGE_READ_IDS_MAX],
                "kinds": kinds,
                "limit": limit,
                "minc": float(min_confidence),
                **(
                    {"test_path_pattern": TEST_PATH_PATTERN}
                    if tests_only or production_only
                    else {}
                ),
                **(
                    {"source_revision": caller_revision, "caller_sites": sites_per_caller}
                    if caller_revision
                    else {}
                ),
                **(
                    {"payload_path_pattern": TEST_PAYLOAD_PATH_PATTERN}
                    if tests_only and caller_revision
                    else {}
                ),
                **({"per_match": int(per_match)} if per_match else {}),
                **({"first_paths": list(first_paths)} if first_paths else {}),
                **({"out_exact": outside[0], "out_prefix": outside[1]} if outside else {}),
            },
        )
        return rows

    async def call_edges_among(
        self, org: str, ns: str, symbol_ids: list[str], *, limit: int
    ) -> list[dict[str, Any]]:
        """The `(from_symbol_id, to_symbol_id)` pairs of live call edges, either tier,
        whose caller and callee are both among the first EDGE_READ_IDS_MAX `symbol_ids`:
        the calls among a review brief's touched definitions, one row a pair, at most
        `limit` pairs. A key read on `to_symbol_id` with liveness as `edges_for_symbols`
        reads it: no FINAL and no predicate on a column ahead of the symbol id."""
        if not symbol_ids:
            return []
        return await self._ch.query_all(
            """
            SELECT from_symbol_id, to_symbol_id
            FROM (
                SELECT tier, from_symbol_id, to_symbol_id, path, line,
                       argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_edges
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND to_symbol_id IN {ids:Array(String)}
                  AND from_symbol_id IN {ids:Array(String)}
                  AND edge_kind = 'calls'
                GROUP BY tier, edge_kind, to_symbol_id, from_symbol_id, path, line
                HAVING is_live = 1
            )
            GROUP BY from_symbol_id, to_symbol_id
            ORDER BY from_symbol_id, to_symbol_id
            LIMIT {limit:UInt32}
            """,
            {
                "org": org,
                "ns": ns,
                "ids": symbol_ids[:EDGE_READ_IDS_MAX],
                "limit": int(limit),
            },
        )

    async def caller_counts(
        self,
        org: str,
        ns: str,
        definitions: dict[str, str],
    ) -> dict[str, dict[str, int]]:
        """Live hop-1 call sites per definition, both tiers, one grouped read on the
        edge table's (org, namespace, tier, to_symbol_id) prefix (the brief's
        `callers_hop1` per touched function). `definitions` maps an edge target id to the
        definition it is an id of (a compiler row's `tier_ids`: parser-tier edges point at
        the parser's id); a site both tiers record, at one file and line, counts once.
        `{definition: {"call_sites": n, "registration": m}}` — `m` of the `n` sites are
        registration functions (the class is reached through a registry;
        `is_registration_caller`'s shape, as one regular expression the statement applies
        to the caller's name). Reads the first CALLER_COUNT_IDS_MAX ids in one statement."""
        ids = [s for s in definitions if s][:CALLER_COUNT_IDS_MAX]
        if not ids:
            return {}
        rows = await self._ch.query_all(
            """
            SELECT transform(to_symbol_id, {ids:Array(String)}, {defs:Array(String)},
                             to_symbol_id) AS definition,
                   uniqExact(path, line) AS call_sites,
                   uniqExactIf(path, line, match(caller_bare, {registrar:String}))
                       AS registration
            FROM (
                SELECT to_symbol_id, from_symbol_id, path, line,
                       argMax(tombstoned_at IS NULL, version) AS is_live,
                       splitByString(
                           '::', splitByChar('(', argMax(from_qualified_name, version))[1]
                       )[-1] AS caller_bare
                FROM loom.code_edges
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND edge_kind = 'calls' AND to_symbol_id IN {ids:Array(String)}
                GROUP BY to_symbol_id, from_symbol_id, path, line
                HAVING is_live = 1
            )
            GROUP BY definition
            """,
            {
                "org": org,
                "ns": ns,
                "ids": ids,
                "defs": [definitions[s] for s in ids],
                "registrar": REGISTRAR_NAME_RE,
            },
        )
        return {
            str(r["definition"]): {
                "call_sites": int(r["call_sites"]),
                "registration": int(r["registration"]),
            }
            for r in rows
        }

    async def use_counts(
        self, org: str, ns: str, ids: Sequence[str], *, excluded_paths: str
    ) -> dict[str, int]:
        """symbol id -> how many definitions outside the paths the regular expression
        `excluded_paths` matches use it: live tree-sitter `calls`, `uses_type`, `inherits`,
        `reads` and `writes` edges into it, one per using definition. A type is used more
        than called, so `code_symbol_stats.fan_in_nontest`, which counts calls, would leave
        out an enum, a model or a table. Keyed on the table's (org, namespace, tier,
        to_symbol_id) prefix; an id no live edge reaches is absent. Reads the first
        USE_COUNT_IDS_MAX ids in one statement."""
        ids = [i for i in ids if i][:USE_COUNT_IDS_MAX]
        if not ids:
            return {}
        rows = await self._ch.query_all(
            """
            SELECT to_symbol_id, uniqExact(from_symbol_id) AS uses
            FROM (
                SELECT to_symbol_id, edge_kind, from_symbol_id, path, line,
                       argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_edges
                WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'treesitter'
                  AND to_symbol_id IN {ids:Array(String)}
                  AND edge_kind IN {kinds:Array(String)}
                  AND from_symbol_id != to_symbol_id
                  AND NOT match(path, {excluded:String})
                GROUP BY to_symbol_id, edge_kind, from_symbol_id, path, line
                HAVING is_live = 1
            )
            GROUP BY to_symbol_id
            """,
            {
                "org": org,
                "ns": ns,
                "ids": ids,
                "kinds": list(_USE_EDGE_KINDS),
                "excluded": excluded_paths,
            },
            settings={"max_execution_time": USE_COUNT_READ_S},
        )
        return {str(r["to_symbol_id"]): int(r["uses"]) for r in rows}

    async def callee_site_counts(
        self, org: str, ns: str, source_ids: list[str], *, min_confidence: float, limit: int
    ) -> dict[str, int]:
        """The call sites of live `calls` edges at `min_confidence` or above, either tier,
        from the first EDGE_READ_IDS_MAX `source_ids`, per target id: the `limit` most
        called targets, most first. A site both tiers record, at one file and line,
        counts once. Callees match `from_symbol_id` on the `by_from` projection, as
        `edges_for_symbols` reads them: no FINAL and no predicate ahead of the id."""
        if not source_ids:
            return {}
        rows = await self._ch.query_all(
            """
            SELECT to_symbol_id, uniqExact(path, line) AS sites
            FROM (
                SELECT tier, to_symbol_id, from_symbol_id, path, line,
                       argMax(tombstoned_at IS NULL, version) AS is_live,
                       argMax(confidence, version) AS confidence
                FROM loom.code_edges
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND from_symbol_id IN {ids:Array(String)} AND edge_kind = 'calls'
                GROUP BY tier, to_symbol_id, from_symbol_id, path, line
                HAVING is_live = 1 AND confidence >= {minc:Float32}
            )
            GROUP BY to_symbol_id
            ORDER BY sites DESC, to_symbol_id
            LIMIT {limit:UInt32}
            """,
            {
                "org": org,
                "ns": ns,
                "ids": source_ids[:EDGE_READ_IDS_MAX],
                "minc": float(min_confidence),
                "limit": int(limit),
            },
        )
        return {str(r["to_symbol_id"]): int(r["sites"]) for r in rows}

    async def test_files_calling(
        self, org: str, ns: str, definitions: dict[str, str], *, limit: int
    ) -> list[dict[str, Any]]:
        """Test files with a live `calls` edge into `definitions` (edge target id -> the
        definition it is an id of; the first 1,000 ids in the caller's order), each with
        how many of the definitions it calls (`callees`), most first, then by path. One
        grouped read on the edge table's (org, namespace, tier, to_symbol_id) prefix; the
        test-path filter runs before the cap, so production callers take none of it."""
        ids = [s for s in definitions if s][:1000]
        if not ids:
            return []
        rows: list[dict[str, Any]] = await self._ch.query_all(
            """
            SELECT path,
                   uniqExact(transform(to_symbol_id, {ids:Array(String)},
                                       {names:Array(String)}, to_symbol_id)) AS callees
            FROM (
                SELECT tier, to_symbol_id, from_symbol_id, path, line,
                       argMax(tombstoned_at IS NULL, version) AS is_live
                FROM loom.code_edges
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND to_symbol_id IN {ids:Array(String)} AND edge_kind = 'calls'
                  AND match(path, {test_path_pattern:String})
                GROUP BY tier, to_symbol_id, from_symbol_id, path, line
                HAVING is_live = 1
            )
            GROUP BY path
            ORDER BY callees DESC, path
            LIMIT {limit:UInt64}
            """,
            {
                "org": org,
                "ns": ns,
                "ids": ids,
                "names": [definitions[s] for s in ids],
                "test_path_pattern": TEST_PATH_PATTERN,
                "limit": int(limit),
            },
        )
        return rows

    async def inherits_written_since(
        self, org: str, ns: str, since: int, *, after: str = ""
    ) -> list[tuple[str, str]]:
        """(class id, path) of the classes after `after`, in id order, whose parser-tier
        `inherits` rows, written or tombstoned, carry a version of `since` (`version_now`)
        or later: up to INHERITS_WRITTEN_PAGE of them, the caller pages on from the last.
        The backfill's edge pass reads which hierarchies it rewrote, after the pass and
        after each round of files it resolves again, over the namespace's parser-tier
        edges."""
        rows = await self._ch.query_all(
            """
            SELECT from_symbol_id, any(path) AS class_path
            FROM loom.code_edges
            WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'treesitter'
              AND edge_kind = 'inherits' AND version >= {since:UInt64}
              AND from_symbol_id > {after:String}
            GROUP BY from_symbol_id
            ORDER BY from_symbol_id
            LIMIT {limit:UInt32}
            """,
            {
                "org": org,
                "ns": ns,
                "since": since,
                "after": after,
                "limit": INHERITS_WRITTEN_PAGE,
            },
        )
        return [(str(r["from_symbol_id"]), str(r["class_path"])) for r in rows]

    async def include_edges(self, org: str, ns: str) -> list[tuple[str, str]]:
        """(from_path, include_target) pairs, live, both tiers."""
        rows = await self._ch.query_all(
            """
            SELECT from_qualified_name AS f, to_qualified_name AS t,
                   argMax(tombstoned_at IS NULL, version) AS is_live
            FROM loom.code_edges
            WHERE org = {org:String} AND namespace = {ns:String}
              AND edge_kind = 'includes'
            GROUP BY f, t
            HAVING is_live = 1
            """,
            {"org": org, "ns": ns},
        )
        return [(str(r["f"]), str(r["t"])) for r in rows]

    async def live_callers_of_symbols(
        self, org: str, ns: str, symbol_ids: list[str], *, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Live `calls` edges into `symbol_ids`, one row per call site (`f`, `t`, `path`,
        `line`), path and line order."""
        rows: list[dict[str, Any]] = await self._ch.query_all(
            """
            SELECT from_qualified_name AS f, to_qualified_name AS t, path, line,
                   argMax(tombstoned_at IS NULL, version) AS is_live
            FROM loom.code_edges
            WHERE org = {org:String} AND namespace = {ns:String}
              AND edge_kind = 'calls' AND to_symbol_id IN {ids:Array(String)}
            GROUP BY f, t, path, line
            HAVING is_live = 1
            ORDER BY path, line
            LIMIT {limit:UInt32}
            """,
            {"org": org, "ns": ns, "ids": symbol_ids, "limit": limit},
        )
        return rows
