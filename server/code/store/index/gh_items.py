"""Reads over loom.code_gh_items: the issues and pull requests the items
sync holds, open or closed, with their heads.

The sync follows the forge to now, whatever commit the index is at. A read that answers
about a number leaves out a pull request merged after the namespace's indexed head
(`_head_until`), as the ledger reads do: it reads as a number the mirror does not hold.
An issue is not a change and an unmerged pull request is outside every head, so both
are read whole. A read that asks about the forge and not the index (when a number was
opened) takes the whole table (`within_head=False`).
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import batched
from typing import Any

from server.code.store.index.base import CodeRepoBase
from server.code.store.index.sql import _head_until


def _merged_inside_head(within_head: bool = True) -> str:
    """The predicate that leaves a pull request merged after the namespace's indexed
    head out of a `code_gh_items` read; `within_head=False` = no predicate. Rendered
    into the SQL text; it binds the statement's own {org:String} and {ns:String}."""
    if not within_head:
        return ""
    return f"AND (NOT is_pr OR merged_at IS NULL OR merged_at <= {_head_until()})"


class GhItemsMixin(CodeRepoBase):
    """Issues and pull requests from the items sync."""

    async def open_pr_numbers(self, org: str, ns: str, *, limit: int = 4000) -> list[int]:
        """The PRs the ledger holds open, newest activity first: the set
        whose heads the mirror carries."""
        rows = await self._ch.query_all(
            """
            SELECT number FROM loom.code_gh_items FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND tombstoned_at IS NULL AND is_pr AND state = 'open'
            ORDER BY updated_at DESC, number DESC
            LIMIT {limit:UInt32}
            """,
            {"org": org, "ns": ns, "limit": int(limit)},
        )
        return [int(r["number"]) for r in rows]

    async def open_pr_heads(self, org: str, ns: str, *, limit: int = 4000) -> dict[int, str]:
        """PR number → the head sha the ledger holds for each open PR (the leader's
        mirror's `refs/pull/N/head`), newest activity first."""
        rows = await self._ch.query_all(
            """
            SELECT number, head_sha FROM loom.code_gh_items FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND tombstoned_at IS NULL AND is_pr AND state = 'open' AND head_sha != ''
            ORDER BY updated_at DESC, number DESC
            LIMIT {limit:UInt32}
            """,
            {"org": org, "ns": ns, "limit": int(limit)},
        )
        return {int(r["number"]): str(r["head_sha"]) for r in rows}

    async def prs_by_head_sha(self, org: str, ns: str, shas: Sequence[str]) -> dict[str, set[int]]:
        """head sha -> the PRs, open or closed, whose head the items sync holds at that sha,
        for each of `shas`. A scan of the namespace's items (`head_sha` has no index), once
        a resolver pass binds its pending shas, at most 500: one field."""
        if not shas:
            return {}
        rows = await self._ch.query_all(
            """
            SELECT number, head_sha FROM loom.code_gh_items FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND tombstoned_at IS NULL AND is_pr AND head_sha IN {shas:Array(String)}
            LIMIT 1000
            """,
            {"org": org, "ns": ns, "shas": sorted(set(shas))},
        )
        out: dict[str, set[int]] = {}
        for r in rows:
            out.setdefault(str(r["head_sha"]), set()).add(int(r["number"]))
        return out

    async def open_prs_for_head_fill(
        self, org: str, ns: str, *, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Open PR rows with every persisted column: the
        PR-history worker re-upserts each with head_sha / base_sha / files
        from the mirror. Newest activity first, so a pushed head is refilled
        soon; rows already filled are read too (the fill compares the mirror's
        tip to `head_sha` and rewrites only when it moved)."""
        rows = await self._ch.query_all(
            """
            SELECT number, is_pr, state, state_reason, author, title, labels,
                   opened_at, closed_at, merged_at, updated_at, head_sha, base_sha, files
            FROM loom.code_gh_items FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND tombstoned_at IS NULL AND is_pr AND state = 'open'
            ORDER BY updated_at DESC, number DESC
            LIMIT {limit:UInt32}
            """,
            {"org": org, "ns": ns, "limit": int(limit)},
        )
        return [dict(r) for r in rows]

    async def gh_prs_matching(
        self,
        org: str,
        ns: str,
        *,
        state: str,
        tokens: list[str],
        paths: list[str],
        days: int = 0,
        limit: int = 400,
    ) -> list[dict[str, Any]]:
        """Open (`state='open'`) or closed-without-merge (`state='closed'`)
        PRs of the ledger that share a file with the draft or a title token
        with it — the only rows code.pr_check's rule can
        score above zero, so the filter is lossless — most shared tokens
        first, then a shared file, then newest activity. `days` bounds the
        closed rows by `closed_at`. The title is tokenised here the way
        `code_tokens` does for the filter only; the handler rescores exactly."""
        if not tokens and not paths:
            return []
        where_state = (
            "AND state = 'open'"
            if state == "open"
            else "AND state = 'closed' AND merged_at IS NULL"
        )
        where_days = (
            "AND closed_at >= now() - INTERVAL {days:UInt32} DAY"
            if state != "open" and days > 0
            else ""
        )
        return await self._ch.query_all(
            f"""
            SELECT number, state, author, title, labels, opened_at, closed_at, updated_at, files,
                   title_hits, file_hit
            FROM (
                SELECT number, state, author, title, labels, opened_at, closed_at, updated_at,
                       files,
                       length(arrayIntersect(
                           arrayMap(x -> lower(x),
                                    extractAll(replaceAll(title, '_', ' '), '[A-Za-z0-9]+')),
                           {{tokens:Array(String)}}
                       )) AS title_hits,
                       hasAny(files, {{paths:Array(String)}}) AS file_hit
                FROM loom.code_gh_items FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND tombstoned_at IS NULL AND is_pr {where_state} {where_days}
            )
            WHERE title_hits > 0 OR file_hit
            ORDER BY title_hits DESC, file_hit DESC, updated_at DESC, number DESC
            LIMIT {{limit:UInt32}}
            """,
            {
                "org": org,
                "ns": ns,
                "tokens": [t for t in tokens if t][:64],
                "paths": [p for p in paths if p][:200],
                "limit": int(limit),
                **({"days": int(days)} if where_days else {}),
            },
        )

    async def pr_heads_by_number(
        self, org: str, ns: str, numbers: list[int]
    ) -> dict[int, dict[str, Any]]:
        """number → {head_sha, base_sha, files} for the rows the items sync is
        about to rewrite: a ReplacingMergeTree upsert replaces
        the whole row, so the sync carries the fill forward instead of
        blanking it on every GitHub update."""
        nums = sorted({int(n) for n in numbers if int(n) > 0})[:1000]
        if not nums:
            return {}
        rows = await self._ch.query_all(
            """
            SELECT number, head_sha, base_sha, files FROM loom.code_gh_items FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND tombstoned_at IS NULL AND number IN {nums:Array(UInt32)}
              AND head_sha != ''
            """,
            {"org": org, "ns": ns, "nums": nums},
        )
        return {int(r["number"]): dict(r) for r in rows}

    async def gh_pr_head(self, org: str, ns: str, number: int) -> dict[str, Any] | None:
        """One PR's ledger row with its head: title, state,
        author, head_sha, base_sha, files. None when the ledger lacks the
        number, it is not a PR, or the PR was merged after the indexed head."""
        if int(number) <= 0:
            return None
        row = await self._ch.query_one(
            f"""
            SELECT number, state, author, title, labels, head_sha, base_sha, files, updated_at
            FROM loom.code_gh_items FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND tombstoned_at IS NULL AND is_pr AND number = {{n:UInt32}}
              {_merged_inside_head()}
            LIMIT 1
            """,
            {"org": org, "ns": ns, "n": int(number)},
        )
        return dict(row) if row else None

    async def items_by_number(
        self, org: str, ns: str, numbers: list[int], *, within_head: bool = True
    ) -> dict[int, dict[str, Any]]:
        """Issue / PR facts from loom.code_gh_items (any state) keyed by
        number: is_pr, state, state_reason, author, title, opened_at,
        closed_at, merged_at. The source of record for existence, kind and
        state-as-of; code_pr_history stays the record for merged PRs' files. A PR
        merged after the indexed head is left out; `within_head=False` reads it too,
        for a caller that asks when a number was opened."""
        nums = sorted({int(n) for n in numbers if int(n) > 0})[:64]
        if not nums:
            return {}
        rows = await self._ch.query_all(
            f"""
            SELECT number, is_pr, state, state_reason, author, title,
                   opened_at, closed_at, merged_at, updated_at
            FROM loom.code_gh_items FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND tombstoned_at IS NULL AND number IN {{nums:Array(UInt32)}}
              {_merged_inside_head(within_head)}
            """,
            {"org": org, "ns": ns, "nums": nums},
        )
        return {int(r["number"]): r for r in rows}

    async def item_states(
        self, org: str, ns: str, numbers: list[int]
    ) -> dict[int, list[dict[str, Any]]]:
        """number -> what the mirror holds of it now, whatever the indexed head: its
        loom.code_gh_items row (`src` "gh", any state) and its loom.code_pr_history row
        (`src` "pr", a merged PR), each when held. Point reads on both tables' sort keys,
        a thousand numbers a statement, at most one row per number per table; unlike
        `items_by_number`, no cap and no head bound, since a memory is out of date when
        its PR merged, indexed or not."""
        out: dict[int, list[dict[str, Any]]] = {}
        for part in batched(sorted({int(n) for n in numbers if int(n) > 0}), 1000):
            rows = await self._ch.query_all(
                """
                SELECT * FROM (
                    SELECT 'gh' AS src, number, is_pr, state, state_reason, title,
                           opened_at, closed_at, merged_at
                    FROM loom.code_gh_items FINAL
                    WHERE org = {org:String} AND namespace = {ns:String}
                      AND number IN {nums:Array(UInt32)} AND tombstoned_at IS NULL
                    UNION ALL
                    SELECT 'pr' AS src, pr_number AS number, true AS is_pr, 'closed' AS state,
                           '' AS state_reason, title,
                           CAST(opened_at AS Nullable(DateTime)) AS opened_at,
                           CAST(NULL AS Nullable(DateTime)) AS closed_at,
                           CAST(merged_at AS Nullable(DateTime)) AS merged_at
                    FROM loom.code_pr_history FINAL
                    WHERE org = {org:String} AND namespace = {ns:String}
                      AND pr_number IN {nums:Array(UInt32)} AND tombstoned_at IS NULL
                )
                LIMIT {lim:UInt32}
                """,
                {"org": org, "ns": ns, "nums": list(part), "lim": 2 * len(part)},
            )
            for r in rows:
                out.setdefault(int(r["number"]), []).append(r)
        return out

    async def branch_states(self, org: str, ns: str, names: list[str]) -> dict[str, dict[str, Any]]:
        """branch name -> the newest merged PR opened from it (`head_ref`): `pr` its number
        and `last_merged_at` its merge time. A name matches the head branch in any case:
        `names` come with their ASCII letters lowercased, and the answer is keyed by
        ClickHouse's `lower(head_ref)`. A branch no merged PR came from is absent. A
        thousand names a statement, one row per name, over one trunk's merged PRs."""
        out: dict[str, dict[str, Any]] = {}
        # '' is what a row written before the column holds, never a branch
        for part in batched(sorted({n for n in names if n}), 1000):
            # The alias is not `merged_at`: ClickHouse would read the `merged_at` inside
            # argMax as the alias, an aggregate inside an aggregate (ILLEGAL_AGGREGATION).
            rows = await self._ch.query_all(
                """
                SELECT lower(head_ref) AS branch, argMax(pr_number, merged_at) AS pr,
                       max(merged_at) AS last_merged_at
                FROM loom.code_pr_history FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND lower(head_ref) IN {names:Array(String)} AND tombstoned_at IS NULL
                GROUP BY branch
                LIMIT {lim:UInt32}
                """,
                {"org": org, "ns": ns, "names": list(part), "lim": len(part)},
            )
            for r in rows:
                out[str(r["branch"])] = r
        return out

    async def merged_past_head(self, org: str, ns: str, pr_number: int) -> bool:
        """Whether the ledger or the items sync records the PR as merged after the
        namespace's indexed head: two point reads on the tables' sort keys. A PR
        neither holds, an unmerged one and one merged inside the head are False."""
        if int(pr_number) <= 0:
            return False
        row = await self._ch.query_one(
            f"""
            SELECT count() AS n FROM (
                SELECT pr_number FROM loom.code_pr_history FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND pr_number = {{pr:UInt32}} AND tombstoned_at IS NULL
                  AND merged_at > {_head_until()}
                UNION ALL
                SELECT number FROM loom.code_gh_items FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND number = {{pr:UInt32}} AND is_pr AND tombstoned_at IS NULL
                  AND merged_at > {_head_until()}
            )
            """,
            {"org": org, "ns": ns, "pr": int(pr_number)},
        )
        return bool(row and int(row["n"]))

    async def gh_item_titles(self, org: str, ns: str, numbers: list[int]) -> dict[int, str]:
        """number -> title for issues/PRs the items sync already holds; the
        lexeme writer folds linked-issue titles in without a GitHub call."""
        nums = sorted({int(n) for n in numbers if n})[:200]
        if not nums:
            return {}
        rows = await self._ch.query_all(
            """
            SELECT number, title FROM loom.code_gh_items FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND number IN {nums:Array(UInt32)} AND tombstoned_at IS NULL
            """,
            {"org": org, "ns": ns, "nums": nums},
        )
        return {int(r["number"]): str(r["title"] or "") for r in rows}
