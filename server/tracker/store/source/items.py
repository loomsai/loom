"""Issue and PR records by number, their graph edges, the bug board's
counts and cells, release blockers and the nightly snapshots.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from server.tracker.domain.catalogue import RISK_SNAPSHOT
from server.tracker.domain.contract import REL_DUPLICATE_OF, REL_FIXES, REL_REFERENCES
from server.tracker.domain.current import CurrentRead, rule_needs
from server.tracker.store.source.base import SourceBase
from server.tracker.store.source.rows import (
    ISSUE_COLS,
    PR_COLS,
    doc_row,
    issue_row,
    pr_row,
    str_list,
    upstream_dt,
)
from server.tracker.store.source.sql import all_tokens, any_tokens, text_match, text_tokens

# A cell's read lists every issue the board counted. The
# largest live cell is 236 open issues (Functions x low); 300
# covers every cell and the statement stays a point read (65-132 ms,
# 117 KB for MergeTree x low, 208 rows).
CELL_LIMIT = 300
# an edge without a creation time sorts before every dated one
_NEVER = datetime.min
# the severity order every ranked read shares
SEVERITY_NAMES = ("critical", "major", "medium", "minor", "low", "unrated")
_RISK_TABLE, _HEALTH_TABLE = "component_risk_snapshot", "release_health_snapshot"
# A release's health row is its counts, read from its current snapshot: a count the
# source defaults reads as none
_HEALTH = (
    *rule_needs(_HEALTH_TABLE),
    f"{_HEALTH_TABLE}.open_blockers",
    f"{_HEALTH_TABLE}.critical_untested",
    f"{_HEALTH_TABLE}.total_items",
)
# The columns a component's risk row shows, and those a test-gap row shows
_RISK_ROW = (
    "total_bugs",
    "critical_bugs",
    "open_bugs",
    "bugs_with_test",
    "bugs_without_test",
    "gap_ratio",
    "risk_score",
    "trend_delta",
    "core_incident_count",
    "support_case_count",
    "reviewer_no_test_count",
    "avg_time_to_fix_days",
)
_GAP_ROW = (
    "total_bugs",
    "bugs_without_test",
    "gap_ratio",
    "risk_score",
    "trend_delta",
    "open_bugs",
    "critical_bugs",
    "core_incident_count",
    "support_case_count",
    "reviewer_no_test_count",
)


def normalise_severities(values: list[str] | None) -> list[str]:
    """The severity names a caller spoke, as the column stores them:
    lower-case, trimmed, known, de-duplicated, in rank order. `unrated`
    is the empty level."""
    if not values:
        return []
    seen: set[str] = set()
    for v in values:
        name = str(v or "").strip().lower()
        if name in SEVERITY_NAMES:
            seen.add("" if name == "unrated" else name)
    return sorted(seen, key=lambda x: SEVERITY_NAMES.index(x or "unrated"))


def _severity_index(name: str) -> int:
    """A stored severity's place in `SEVERITY_NAMES`; empty or unknown ranks as unrated."""
    name = (name or "").strip().lower()
    return SEVERITY_NAMES.index(name if name in SEVERITY_NAMES else "unrated")


_SEVERITY_RANK = (
    "multiIf(severity_level = 'critical', 0, severity_level = 'major', 1,"
    " severity_level = 'medium', 2, severity_level = 'low', 3, 4)"
)
# The board's per-cell counts, each a part of the `severity_board` template
_BOARD_COUNTS = {
    "untested": "countIf(coalesce(has_test, 0) = 0)",
    "flaky": "countIf(is_flaky_test = 1)",
    "bisected": "countIf(triage_bisect_outcome != '')",
}


class ItemReads(SourceBase):
    """Readers of the item tables, the edge graph and the nightly snapshots."""

    async def item_counts(self, org: str, ns: str) -> dict[str, Any]:
        """How much the source holds and how fresh it is, under the
        namespace's predicate (the dashboard's source card):
        `{issues, prs, last_refresh_at}`. Two bounded count reads, cached.
        """
        priv = self._item_scope()

        async def one(table: str) -> dict[str, Any]:
            rows = await self._rows(
                f"count:{table}",
                f"SELECT count() AS n, max(updated_at) AS newest FROM {self.db}.{table} FINAL"
                f" WHERE {priv}1",
                {},
                cache_key=[table],
            )
            return rows[0] if rows else {}

        issues, prs = await asyncio.gather(one("github_issues"), one("github_prs"))
        newest = max(
            (str(r.get("newest") or "") for r in (issues, prs) if r.get("newest")), default=""
        )
        return {
            "issues": int(issues.get("n") or 0),
            "prs": int(prs.get("n") or 0),
            "last_refresh_at": newest,
        }

    async def items_by_number(
        self, org: str, ns: str, numbers: list[int]
    ) -> dict[int, dict[str, Any]]:
        """Issue and PR rows keyed by number (≤ 64), across the namespace's
        repositories. A number is repository-global for one repository; with
        several repositories the first match wins."""
        nums = sorted({int(n) for n in numbers if int(n) > 0})[:64]
        repos = self.repos()
        if not nums or not repos:
            return {}
        refs = [f"{repo}#{n}" for repo in repos for n in nums]
        priv = self._item_scope()
        # two key reads side by side: the issue and PR column lists differ in
        # width, so one UNION ALL is refused (verified live)
        issues, prs = await asyncio.gather(
            self._rows(
                "items_issues",
                f"""SELECT 'issue' AS kind, {ISSUE_COLS}
                    FROM {self.db}.github_issues FINAL
                    WHERE {priv}source_id IN {{refs:Array(String)}}""",
                {"refs": refs},
                cache_key=refs,
            ),
            self._rows(
                "items_prs",
                f"""SELECT 'pr' AS kind, {PR_COLS}
                    FROM {self.db}.github_prs FINAL
                    WHERE {priv}source_id IN {{refs:Array(String)}}""",
                {"refs": refs},
                cache_key=refs,
            ),
        )
        out: dict[int, dict[str, Any]] = {}
        for r in [*issues, *prs]:
            row = issue_row(r) if r.get("kind") == "issue" else pr_row(r)
            if row["number"] > 0 and row["number"] not in out:
                out[row["number"]] = row
        return out

    async def issue_text(self, org: str, ns: str, number: int, *, chars: int = 6000) -> str:
        """Title and the head of the body of one issue — the text the bisect
        derives its greppable patterns from. One keyed read."""
        repos = self.repos()
        if not repos or int(number) <= 0:
            return ""
        refs = [f"{repo}#{int(number)}" for repo in repos]
        sql = f"""
            SELECT title, substring(body, 1, {{chars:UInt32}}) AS body
            FROM {self.db}.github_issues FINAL
            WHERE {self._item_scope()}source_id IN {{refs:Array(String)}}
            LIMIT 1
        """
        rows = await self._rows(
            "issue_text",
            sql,
            {"refs": refs, "chars": max(200, min(int(chars), 20000))},
            cache_key=[refs, chars],
        )
        if not rows:
            return ""
        return f"{rows[0].get('title') or ''}\n{rows[0].get('body') or ''}"

    async def edges_from(
        self,
        org: str,
        ns: str,
        refs: list[str],
        rel_types: list[str] | None = None,
        *,
        budget_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """The graph around `refs` (`repo#number`): edges asserted FROM them
        (`direction = out`) and TO them (`direction = in`), the other end
        resolved to its current `repo#number`. `rel_types` are relation names
        (`contract.CONTRACT_RELATIONS`), None every registered one; each edge
        answers its relation name, whichever spelling the view wrote. Rows of
        one (relation, from, to) are one edge. A ref outside the namespace's
        scope has no edges, and an end outside it is dropped with its edge. An
        item's edges are read under every id an edge row may name it by
        (`_our_items`)."""
        wanted = sorted({str(r) for r in refs if r})[:64]
        if not wanted:
            return []
        spellings, relations = await self._relation_arrays(*{str(r) for r in rel_types or [] if r})
        if not spellings:
            return []
        budget = budget_ms or self._text_budget()
        ours = await self._our_items(wanted, budget_ms=budget)
        if not ours:
            return []
        ids = sorted(ours)
        # the limit counts logical links: the grouping runs over the rows the scan reads
        sql = f"""
            SELECT relation, from_id, to_id, any(from_type) AS from_type,
                   any(to_type) AS to_type, max(created_at) AS created_at
            FROM (
                SELECT transform(rel_type, {{spellings:Array(String)}}, {{names:Array(String)}}, '')
                           AS relation,
                       from_type, to_type, from_id, to_id, created_at
                FROM {self.db}.edges
                WHERE (from_id IN {{ids:Array(UUID)}} OR to_id IN {{ids:Array(UUID)}})
                  AND rel_type IN {{spellings:Array(String)}}
            )
            GROUP BY relation, from_id, to_id
            ORDER BY relation, from_id, to_id
            LIMIT 2000
        """
        # `edges` is keyed (rel_type, from_id, to_id), so a read by our ids is a
        # scan whatever its shape, and the graph reads under the scan budget
        raw = await self._rows(
            "edges",
            sql,
            {"ids": ids, "spellings": spellings, "names": relations},
            cache_key=[ids, spellings, relations],
            budget_ms=budget,
        )
        edges: list[dict[str, Any]] = []
        for e in raw:
            fid, tid = str(e.get("from_id") or ""), str(e.get("to_id") or "")
            outward = fid in ours
            mine = ours.get(fid if outward else tid)
            if mine is None:
                continue
            edges.append(
                {
                    **e,
                    "our_ref": mine,
                    "other_id": tid if outward else fid,
                    "direction": "out" if outward else "in",
                    "other_type": str(e.get("to_type" if outward else "from_type") or ""),
                }
            )
        if not edges:
            return []
        far = {str(e["other_id"]): str(e["other_type"]) for e in edges if e["other_id"]}
        resolved = await self._resolve_far(
            dict(sorted(far.items())[:512]), tag="edge_refs", budget_ms=budget
        )
        # a source can hold one link under two forms of an end (written while the item
        # was private and again once public, or before and after a move), and two ids
        # can resolve to one ref: one edge per (relation, ends, direction), the newest kept
        out: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for e in edges:
            other = resolved.get(str(e.get("other_id")))
            if not other:
                continue
            outward = e.get("direction") == "out"
            edge: dict[str, Any] = {
                "src_kind": str(e.get("from_type" if outward else "to_type") or ""),
                "src_ref": str(e.get("our_ref") or ""),
                "rel_type": str(e.get("relation") or ""),
                "dst_kind": str(e.get("to_type" if outward else "from_type") or ""),
                "dst_ref": str(other.get("source_id") or ""),
                "direction": "out" if outward else "in",
                "observed_at": upstream_dt(e.get("created_at")),
            }
            key = (edge["rel_type"], edge["src_ref"], edge["dst_ref"], edge["direction"])
            kept = out.get(key)
            if kept is None or (edge["observed_at"] or _NEVER) > (kept["observed_at"] or _NEVER):
                out[key] = edge
        return sorted(out.values(), key=lambda x: (x["rel_type"], x["dst_ref"], x["direction"]))

    async def duplicates_of(
        self, org: str, ns: str, *, number: int, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Issues the graph marks as duplicates of, duplicated by, or
        referenced by or from the issue or PR `number` (either direction), with
        their state — the "already reported" answer a triager wants first.
        `rel_type` is the relation name (`duplicate_of` or `references`)."""
        repos = self.repos()
        if not repos or int(number) <= 0:
            return []
        spellings, relations = await self._relation_arrays(REL_DUPLICATE_OF, REL_REFERENCES)
        if not spellings:
            return []
        refs = [f"{repo}#{int(number)}" for repo in repos]
        ids = sorted(await self._our_items(refs))
        if not ids:
            return []
        priv = self._item_scope()
        # `ids` is every form of the row in scope `number` names, an issue or a PR; the
        # side an edge is ours on is the one naming one of them, and the other end matches
        # an issue row under every form it answers to. Rows of one relation and other end
        # are one link, and an issue linked under two of our forms is answered once, so the
        # limit counts issues
        sql = f"""
            WITH linked AS (
                SELECT transform(rel_type, {{spellings:Array(String)}}, {{names:Array(String)}},
                                 '') AS relation,
                       from_id IN {{ids:Array(UUID)}} AS from_ours,
                       if(from_ours, 'out', 'in') AS direction,
                       if(from_ours, to_id, from_id) AS other_id
                FROM {self.db}.edges
                WHERE rel_type IN {{spellings:Array(String)}}
                  AND (from_ours OR to_id IN {{ids:Array(UUID)}})
                GROUP BY relation, from_ours, other_id
            )
            SELECT l.relation AS rel_type, l.direction AS direction, i.source_id AS source_id,
                   i.url AS url, i.title AS title, i.severity_level AS severity_level,
                   i.primary_component AS primary_component, i.created_at AS created_at,
                   i.closed_at AS closed_at, i.state_reason AS state_reason
            FROM linked AS l
            INNER JOIN (SELECT f AS end_id, source_id, url, title, severity_level,
                               primary_component, created_at, closed_at, state_reason
                        FROM {self.db}.github_issues FINAL
                        ARRAY JOIN {self._end_forms("github_issues")} AS f
                        WHERE {priv}f IN (SELECT other_id FROM linked)) AS i
              ON i.end_id = l.other_id
            ORDER BY rel_type = {{duplicate:String}} DESC, created_at DESC
            LIMIT 1 BY rel_type, direction, source_id
            LIMIT {{limit:UInt32}}
        """
        lim = max(1, min(int(limit), 50))
        # the edge graph and the issues it names are scans, so the read takes the scan
        # budget, as `edges_from` does
        rows = await self._rows(
            "duplicates",
            sql,
            {
                "ids": ids,
                "spellings": spellings,
                "names": relations,
                "duplicate": REL_DUPLICATE_OF,
                "limit": lim,
            },
            cache_key=["dups", ids, lim, spellings, relations],
            budget_ms=self._text_budget(),
        )
        return [
            {
                **doc_row(r, "github_issue"),
                "rel_type": str(r.get("rel_type") or ""),
                "direction": str(r.get("direction") or ""),
                "state_reason": str(r.get("state_reason") or ""),
            }
            for r in rows
        ]

    async def component_risk_latest(
        self, org: str, ns: str, components: list[str], *, unknown_lacks: bool = False
    ) -> dict[str, dict[str, Any]]:
        """Each component's current snapshot row (≤ 64): its latest within the rule's
        window (`current.CURRENT`), with `snapshot_date`, `snapshot_at` and what it
        counted; a component without a recent snapshot maps to what the read counted
        alone. Snapshots are repository-agnostic aggregates (counts, ratios); any tracker
        namespace serves them. An empty dict when the source lacks the snapshot's counts:
        `tracker.component` and the ask route call this outside the router's `needs`, as
        a part of their answer (`unknown_lacks`, see `lacking`)."""
        comps = sorted({str(c) for c in components if c})[:64]
        if not comps or await self.lacking(RISK_SNAPSHOT, unknown_lacks=unknown_lacks):
            return {}
        cur = await self._current(_RISK_TABLE)
        current = cur.sql(*_RISK_ROW, key_filter="component IN {comps:Array(String)}")
        sql = f"""
            SELECT component, toDate(snapshot_at) AS snapshot_date, snapshot_at,
                   {", ".join(_RISK_ROW)}
            FROM {current}
        """
        rows = await self._rows("risk", sql, {"comps": comps, **cur.params}, cache_key=comps)
        found = {str(r["component"]): r for r in rows}
        return {c: {**found.get(c, {}), "counted": cur.counted} for c in comps}

    async def test_gap_components(
        self, org: str, ns: str, *, limit: int = 10, min_bugs: int = 20, days: int = 365
    ) -> list[dict[str, Any]]:
        """Components by untested-bug ratio, each from its current snapshot row
        (`current.CURRENT`) with `snapshot_at` and what it counted, at least `min_bugs`
        bugs."""
        cur = await self._current(_RISK_TABLE)
        sql = f"""
            SELECT component, {", ".join(_GAP_ROW)}, toDate(snapshot_at) AS snapshot_date,
                   snapshot_at
            FROM {cur.sql(*_GAP_ROW)}
            WHERE total_bugs >= {{min_bugs:UInt32}}
            ORDER BY gap_ratio DESC, total_bugs DESC
            LIMIT {{limit:UInt32}}
        """
        lim = max(1, min(int(limit), 50))
        rows = await self._rows(
            "test_gaps",
            sql,
            {"min_bugs": max(1, int(min_bugs)), "limit": lim, **cur.params},
            cache_key=[min_bugs, lim],
        )
        return [
            {
                **{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()},
                "counted": cur.counted,
            }
            for r in rows
        ]

    async def release_items(self, org: str, ns: str, version: str) -> list[dict[str, Any]]:
        """Blocker rows of one release version for the namespace's repositories, plus its
        current health snapshot as an `item_kind = health` row with what the read counted;
        a release without one in the window has a health row of what was counted alone."""
        repos = self.repos()
        if not repos:
            return []
        # The health row reads an optional table; a source without it, not
        # known to have it, or without its counts, answers the blockers alone
        # instead of failing the read or claiming no blocker.
        params: dict[str, Any] = {"v": version, "repos": repos}
        health = ""
        cur: CurrentRead | None = None
        if not await self.lacking(_HEALTH, unknown_lacks=True):
            cur = await self._current(_HEALTH_TABLE)
            snapshot = cur.sql(
                "open_blockers",
                "critical_untested",
                "total_items",
                key_filter="release_version = {v:String}",
            )
            health = f"""
            UNION ALL
            SELECT 'health', 'health', '', '', '', snapshot_at,
                   open_blockers, critical_untested, total_items, toDate(snapshot_at)
            FROM {snapshot}"""
            params.update(cur.params)
        sql = f"""
            SELECT 'blocker' AS item_kind,
                   concat(issue_repo, '#', toString(issue_number)) AS item_ref,
                   status, issue_state, fix_version, updated_at,
                   toUInt32(0) AS open_blockers, toUInt32(0) AS critical_untested,
                   toUInt32(0) AS total_items, toDate(updated_at) AS snapshot_date
            FROM {self.db}.release_items FINAL
            WHERE release_version = {{v:String}} AND issue_repo IN {{repos:Array(String)}}{health}
        """
        rows = await self._rows("release", sql, params, cache_key=[version, repos])
        if cur is not None:
            # the health row says what it counted; without a current snapshot, a health
            # row says only that
            if not any(r.get("item_kind") == "health" for r in rows):
                rows = [*rows, {"item_kind": "health", "item_ref": "health"}]
            rows = [
                {**r, "counted": cur.counted} if r.get("item_kind") == "health" else r for r in rows
            ]
        return sorted(rows, key=lambda r: (str(r.get("item_kind")), str(r.get("item_ref"))))

    async def release_blockers_with_fixes(
        self, org: str, ns: str, *, version: str, limit: int = 30
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Open blockers of a release with the PRs that fix them (graph
        `fixes` edges) and whether those merged and in which release —
        the "blocked but already fixed" list, with assignees. The fixes are a
        part: a source whose PRs carry no merge flag gets the blockers alone, as
        `rows` beside `not_provided` naming the flag."""
        repos = self.repos()
        if not repos:
            return []
        lim = max(1, min(int(limit), 100))
        blockers = await self._rows(
            "release_blockers",
            f"""SELECT concat(issue_repo, '#', toString(issue_number)) AS sid
                FROM {self.db}.release_items FINAL
                WHERE release_version = {{v:String}} AND issue_repo IN {{repos:Array(String)}}
                  AND status = 'Blockers' AND issue_state = 'OPEN'
                LIMIT {{limit:UInt32}}""",
            {"v": version, "repos": repos, "limit": lim},
            cache_key=[version, repos, lim],
        )
        sids = sorted({str(b.get("sid") or "") for b in blockers if b.get("sid")})
        if not sids:
            return []
        lacking = await self._parts_lacking("release_blockers")
        # the blockers' issue rows by key, which give every id an edge may name each by;
        # then their `fixes` edges joined to the fixing PRs under every form an edge end
        # names each by, whose ids are not in their sort key: a scan of two narrow columns,
        # under the text budget as `fix_prs_of_issues`
        issues = await self._item_rows(
            "blocker_issues",
            sids,
            tables=("github_issues",),
            cols=("url", "title", "severity_level", "primary_component", "assignees"),
        )
        ours = self._forms_of(issues)
        ids = sorted(ours)
        # a lacking `fixes` part reads no edges, nor the registry that spells them
        fix_spellings = [] if lacking or not ids else await self._spellings(REL_FIXES)
        fixes = (
            f"SELECT DISTINCT to_id, from_id FROM {self.db}.edges"
            " WHERE rel_type IN {fixes:Array(String)} AND to_id IN {ids:Array(UUID)}"
        )
        fixed = (
            await self._rows(
                "blocker_fixes",
                f"""SELECT e.to_id AS to_id, p.source_id AS source_id,
                           p.is_merged AS is_merged, p.minor_version AS minor_version
                    FROM ({fixes}) AS e
                    INNER JOIN (
                        SELECT f AS end_id, source_id, is_merged, minor_version
                        FROM {self.db}.github_prs FINAL
                        ARRAY JOIN {self._end_forms("github_prs")} AS f
                        WHERE {self._item_scope()}f IN (SELECT from_id FROM ({fixes}))
                    ) AS p ON p.end_id = e.from_id
                    LIMIT 1000""",
                {"fixes": fix_spellings, "ids": ids},
                cache_key=[ids, fix_spellings],
                budget_ms=self._text_budget(),
            )
            if fix_spellings
            else []
        )
        merged: dict[str, list[str]] = {}
        open_: dict[str, list[str]] = {}
        releases: dict[str, list[str]] = {}
        for f in fixed:
            sid = ours.get(str(f.get("to_id") or ""))
            if sid is None:
                continue
            ref = str(f.get("source_id") or "")
            if int(f.get("is_merged") or 0) == 1:
                merged.setdefault(sid, []).append(ref)
                if f.get("minor_version"):
                    releases.setdefault(sid, []).append(str(f["minor_version"]))
            else:
                open_.setdefault(sid, []).append(ref)
        out = []
        for r in issues:
            sid = str(r.get("source_id") or "")
            row: dict[str, Any] = {
                "source_id": sid,
                "url": str(r.get("url") or ""),
                "title": str(r.get("title") or "")[:140],
                "severity": str(r.get("severity_level") or ""),
                "component": str(r.get("primary_component") or ""),
                "assignees": str_list(r.get("assignees")),
            }
            if not lacking:
                row["merged_fixes"] = sorted(set(merged.get(sid, [])))
                row["open_fixes"] = sorted(set(open_.get(sid, [])))
                row["fix_releases"] = sorted(set(releases.get(sid, [])))
            out.append(row)
        out.sort(
            key=lambda x: (
                -len(x.get("merged_fixes", ())),
                _severity_index(str(x["severity"])),
                x["source_id"],
            )
        )
        return {"rows": out[:lim], "not_provided": lacking} if lacking else out[:lim]

    async def open_issues_by_component(
        self,
        org: str,
        ns: str,
        component: str,
        *,
        limit: int = 10,
        severities: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Open issues of one component, most severe first, then newest.
        `severities` keeps the cell the board counted —
        `severity_level IN (...)`, the stored values being lower-case
        (`critical | medium | low`, verified live), so the
        names are normalised here and the column stays index-served — and
        lifts the ceiling from 50 to `CELL_LIMIT`, so a cell lists every
        issue it counts (the largest live cell is 236)."""
        repos = self.repos()
        if not repos:
            return []
        sevs = normalise_severities(severities)
        sev_pred = "AND severity_level IN {sev:Array(String)}" if sevs else ""
        sql = f"""
            SELECT {ISSUE_COLS}
            FROM {self.db}.github_issues FINAL
            WHERE {self._item_scope()}primary_component = {{component:String}}
              AND closed_at <= toDateTime64(0, 3)
              {sev_pred}
            ORDER BY multiIf(severity_level = 'critical', 0, severity_level = 'major', 1,
                             severity_level = 'medium', 2, 3) ASC,
                     created_at DESC
            LIMIT {{limit:UInt32}}
        """
        lim = max(1, min(int(limit), CELL_LIMIT if sevs else 50))
        params: dict[str, Any] = {"component": component, "limit": lim}
        if sevs:
            params["sev"] = sevs
        rows = await self._rows(
            "open_issues",
            sql,
            params,
            cache_key=[component, repos, lim, sevs],
        )
        return [issue_row(r) for r in rows]

    async def open_issue_counts_by_severity(
        self,
        org: str,
        ns: str,
        *,
        components: list[str] | None = None,
        days: int = 0,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """The bug board: open issues of the namespace's
        repositories counted per `(primary_component, severity_level)` cell,
        every component or the ones named (≤ 64), opened in the last `days`
        days (0 = every open issue). One aggregating statement over
        `github_issues FINAL`, ≤ 2000 cells, components alphabetical and
        the severities most severe first. `untested` counts the cells' issues
        with no linked test (`has_test` is Nullable upstream and NULL on
        most open issues — no test is known, so none is claimed); `flaky` the
        flaky-test issues; `bisected` the ones the triage bot bisected. A count
        whose column the source lacks or defaults is None in every cell, and the
        cells come back as `rows` beside `not_provided` naming it."""
        repos = self.repos()
        if not repos:
            return []
        # a count over a default is no count (a default `has_test` is NULL on every
        # row: counted, every issue is untested): the source's missing ones are None
        lacking = await self._parts_lacking("severity_board")
        held = [part for part in _BOARD_COUNTS if part not in lacking]
        comps = sorted({str(c) for c in (components or []) if c})[:64]
        window = int(days or 0)
        conds = [
            f"{self._item_scope()}closed_at <= toDateTime64(0, 3)",
        ]
        params: dict[str, Any] = {}
        if comps:
            conds.append("primary_component IN {comps:Array(String)}")
            params["comps"] = comps
        if window > 0:
            conds.append("created_at >= now64(3) - INTERVAL {days:UInt32} DAY")
            params["days"] = self._window(window)
        # `severity_level` is the contract's name; upstream has no level
        # column, so the contract aliases the name to `severity`
        # (the label class: '', bug, crash, memory, major),
        # so the alias is given in SELECT only
        counts = "".join(f", {_BOARD_COUNTS[part]} AS {part}" for part in held)
        sql = f"""
            SELECT primary_component AS component, severity_level AS severity,
                   count() AS open{counts}
            FROM {self.db}.github_issues FINAL
            WHERE {" AND ".join(conds)}
            GROUP BY primary_component, severity_level
            HAVING count() > 0
            ORDER BY primary_component ASC, {_SEVERITY_RANK} ASC
            LIMIT 2000
        """
        rows = await self._rows(
            "severity_board", sql, params, cache_key=[comps, params.get("days", 0), held]
        )
        cells = [
            {
                "component": str(r.get("component") or ""),
                "severity": str(r.get("severity") or "") or "unrated",
                "open": int(r.get("open") or 0),
                **{part: int(r.get(part) or 0) if part in held else None for part in _BOARD_COUNTS},
            }
            for r in rows
        ]
        return {"rows": cells, "not_provided": lacking} if lacking else cells

    async def flaky_issues_matching(
        self, org: str, ns: str, test_name: str, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Flaky-test issues whose title carries every token of `test_name`
        (the upstream title text index), newest first."""
        repos = self.repos()
        toks = text_tokens(test_name)
        if not repos or not toks:
            return []
        lim = max(1, min(int(limit), 50))
        params: dict[str, Any] = {"limit": lim}
        sql = f"""
            SELECT {ISSUE_COLS}
            FROM {self.db}.github_issues FINAL
            WHERE {self._item_scope()}is_flaky_test = 1
              AND {all_tokens("title", toks, params)}
            ORDER BY created_at DESC
            LIMIT {{limit:UInt32}}
        """
        rows = await self._rows(
            "flaky", sql, params, cache_key=[toks, repos, lim], budget_ms=self._text_budget()
        )
        return [issue_row(r) for r in rows]

    async def open_issues_naming(
        self, org: str, ns: str, tokens: list[str], *, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Open issues whose text carries any of `tokens` (function names the
        upstream body index tokenises), most severe first, then newest — "a
        bug is already reported in the function you are changing"."""
        repos = self.repos()
        toks = sorted({t for t in tokens if t})
        if not repos or not toks:
            return []
        lim = max(1, min(int(limit), 20))
        params: dict[str, Any] = {"limit": lim}
        sql = f"""
            SELECT {ISSUE_COLS}
            FROM {self.db}.github_issues FINAL
            WHERE {self._item_scope()}closed_at <= toDateTime64(0, 3)
              AND {any_tokens("body", toks, params)}
            ORDER BY multiIf(severity_level = 'critical', 0, severity_level = 'major', 1,
                             severity_level = 'medium', 2, 3) ASC,
                     created_at DESC
            LIMIT {{limit:UInt32}}
        """
        rows = await self._rows(
            "issues_naming",
            sql,
            params,
            cache_key=[toks, repos, lim],
            budget_ms=self._text_budget(),
        )
        return [issue_row(r) for r in rows]

    async def similar_bugs(
        self,
        org: str,
        ns: str,
        *,
        text: str,
        component: str = "",
        version: str = "",
        days: int = 730,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Bugs whose title or body carries every token of `text`, across the
        sources the namespace may see: its repositories' public issues on a
        standard namespace; on a restricted one also the private issues,
        incidents and escalations its audience reaches. Component and version
        narrow it; newest first, then most reacted."""
        toks = text_tokens(text)
        if len(" ".join(toks)) < 4:
            return []
        params: dict[str, Any] = {
            "days": self._window(days),
            "limit": max(1, min(int(limit), 50)),
        }
        conds = [text_match(toks, params), "created_at >= now64(3) - INTERVAL {days:UInt32} DAY"]
        if component:
            conds.append("primary_component = {component:String}")
            params["component"] = component
        if version:
            conds.append(
                "(has(affected_versions, {version:String}) OR position(body, {version:String}) > 0)"
            )
            params["version"] = version
        scope = await self._bugs_scope()
        sql = f"""
            SELECT source_id, url, title, source, severity_level, primary_component, labels,
                   affected_versions, has_test, reactions_total, created_at, closed_at,
                   error_type, top_function
            FROM {self.db}.qa_bugs
            WHERE {scope} AND {" AND ".join(conds)}
            ORDER BY {all_tokens("title", toks, params)} DESC, created_at DESC, reactions_total DESC
            LIMIT {{limit:UInt32}}
        """
        # title hits first: body-only matches were the noise in the live read
        rows = await self._rows(
            "similar_bugs", sql, params, cache_key=params, budget_ms=self._text_budget()
        )
        if rows or len(toks) < 2:
            return [doc_row(r, str(r.get("source") or "")) for r in rows]
        # nothing carries every token: the rows carrying the most of them,
        # marked partial, so a triager sees the nearest reports rather than none
        score = " + ".join(
            f"(hasAnyTokens(title, {{t{i}:Array(String)}})"
            f" OR hasAnyTokens(body, {{t{i}:Array(String)}}))"
            for i in range(len(toks))
        )
        conds[0] = f"({any_tokens('title', toks, params)} OR {any_tokens('body', toks, params)})"
        sql = f"""
            SELECT source_id, url, title, source, severity_level, primary_component, labels,
                   affected_versions, has_test, reactions_total, created_at, closed_at,
                   error_type, top_function, {score} AS matched
            FROM {self.db}.qa_bugs
            WHERE {scope} AND {" AND ".join(conds)}
              AND {score} >= {{need:UInt32}}
            ORDER BY matched DESC, created_at DESC, reactions_total DESC
            LIMIT {{limit:UInt32}}
        """
        params["need"] = max(1, len(toks) - 1)
        rows = await self._rows(
            "similar_bugs_partial",
            sql,
            params,
            cache_key=["partial", params],
            budget_ms=self._text_budget(),
        )
        return [
            {
                **doc_row(r, str(r.get("source") or "")),
                "partial": True,
                "matched_tokens": int(r.get("matched") or 0),
                "of_tokens": len(toks),
            }
            for r in rows
        ]
