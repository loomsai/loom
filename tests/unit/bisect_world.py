"""A tracker's reads for a bisect, over made-up rows: an issue whose body a bot wrote into,
the issue corpus's statistics, the scan's merged pull requests, a code index that resolves
one symbol, and a window of pull requests for the fusion."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.tracker.domain.errors import TrackerUnavailable

SRC = "src/Storages/MergeTree/MergeTreeData.cpp"

BODY = """Wrong results with `ORDER BY sqrt(c0)`: `KeyCondition` drops rows.
cc @MorganLee please look
<!-- ch-version-info:start -->
### Version info
- Resolved by: #106507
<!-- ch-version-info:end -->
_ClickGap · Finding: `h_issue_106262`_
<!-- clickgap-triage v1
introduced_by_pr: 89982
introduced_at_commit: edae50c1670d131c06cf036ac174690cc48191af
tagged_owners:
  - login: averymorganlee
    kind: introducer_author
-->
KeyCondition checkInHyperrectangle index_granularity KeyCondition allow_suspicious_indices
edae50c1670d131c06cf036ac174690cc48191af"""

STATS = {
    "n": 22251,
    "df": {
        "keycondition": 200,
        "index": 5000,
        "granularity": 3000,
        "allow": 4000,
        "suspicious": 800,
        "indices": 1500,
    },
}


class BisectRepo:
    """The code index: `loadDataParts` resolves to `SRC`; no pull request has a record."""

    async def symbols_by_name(
        self, org: str, ns: str, name: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        return [{"path": SRC}] if "loadDataParts" in name else []

    async def pr_records_by_number(
        self, org: str, ns: str, numbers: list[int]
    ) -> dict[int, dict[str, Any]]:
        return {}


class BisectSource:
    """A tracker holding `issue` (its text `text`), its graph `edges`, the scan's `prs`, a
    component's `dirs`, PR `changes` and the corpus `stats` (`"down"` raises). `scan` keeps
    the scan's arguments and `calls` the reads made."""

    def __init__(
        self,
        issue: dict[str, Any],
        *,
        edges: list[dict[str, Any]] | None = None,
        prs: list[dict[str, Any]] | None = None,
        dirs: list[str] | None = None,
        changes: dict[int, Any] | None = None,
        stats: dict[str, Any] | str | None = None,
        text: str = BODY,
    ) -> None:
        self.issue, self.edges, self.prs = issue, edges or [], prs or []
        self.dirs, self.changes, self.stats, self.text = dirs or [], changes or {}, stats, text
        self.scan: dict[str, Any] | None = None
        self.calls: list[str] = []
        self.rels: Any = None

    def repos(self) -> list[str]:
        return ["ClickHouse/ClickHouse"]

    async def items_by_number(
        self, org: str, ns: str, nums: list[int]
    ) -> dict[int, dict[str, Any]]:
        self.calls.append("items")
        return {n: self.issue for n in nums if n == self.issue["number"]}

    async def edges_from(
        self, org: str, ns: str, refs: Any, rels: Any = None, *, budget_ms: Any = None
    ) -> list[dict[str, Any]]:
        self.calls.append("edges")
        self.rels = rels
        return list(self.edges)

    async def issue_text(self, org: str, ns: str, number: int, *, chars: int = 6000) -> str:
        return self.text

    async def token_stats(self, org: str, ns: str) -> dict[str, Any]:
        self.calls.append("vocab")
        if isinstance(self.stats, str):  # "down"
            raise TrackerUnavailable("vocab timeout")
        return dict(self.stats or {})

    async def component_dirs(
        self, org: str, ns: str, component: str, *, limit: int = 8, min_lift: float = 1.5
    ) -> list[dict[str, Any]]:
        self.calls.append(f"dirs:{component}:{limit}:{min_lift}")
        return [{"dir": d, "prs": 10, "lift": 3.0} for d in self.dirs]

    async def pr_change(self, org: str, ns: str, number: int) -> Any:
        self.calls.append(f"change:{number}")
        return self.changes.get(number)

    async def merged_prs_touching(
        self,
        org: str,
        ns: str,
        paths: list[str],
        versions: list[str],
        *,
        symbols: Any = None,
        patterns: Any = None,
        dirs: Any = None,
        scope_patterns: Any = None,
        pattern_weights: Any = None,
        limit: int = 20,
        before: Any = None,
        after: Any = None,
    ) -> list[dict[str, Any]]:
        self.scan = {
            "paths": list(paths),
            "versions": list(versions),
            "dirs": list(dirs or []),
            "scope_patterns": list(scope_patterns or []),
            "pattern_weights": dict(pattern_weights or {}),
            "patterns": list(patterns or []),
        }
        return list(self.prs)


def issue_record(**kw: Any) -> dict[str, Any]:
    """Issue 106262's record: reproduces on master, 26.6 and 26.5, clean on 26.3; `kw`
    overrides."""
    base = {
        "repo": "ClickHouse/ClickHouse",
        "number": 106262,
        "is_pr": 0,
        "title": "Wrong results",
        "primary_component": "SkipIndex",
        "reproduces_on": ["master", "26.6", "26.5"],
        "clean_on": ["26.3"],
        "affected_versions": [],
        "introduced_commit": "",
        "labels": [],
    }
    return {**base, **kw}


def scan_prs() -> list[dict[str, Any]]:
    """Two merged PRs of 26.5 the scan finds, each adding one of the report's patterns."""
    return [
        {
            "pr_number": 700,
            "title": "Fix KeyCondition",
            "author": "a",
            "matched_paths": [],
            "added_patterns": ["checkInHyperrectangle"],
            "matched_patterns": ["checkInHyperrectangle"],
            "merged_at": datetime(2026, 4, 1),
            "minor_version": "26.5",
            "has_test": 1,
            "url": "u/700",
        },
        {
            "pr_number": 701,
            "title": "Tune granularity",
            "author": "b",
            "matched_paths": [],
            "added_patterns": ["index_granularity"],
            "matched_patterns": ["index_granularity"],
            "merged_at": datetime(2026, 4, 2),
            "minor_version": "26.5",
            "has_test": 0,
            "url": "u/701",
        },
    ]


def window_row(n: int, title: str, files: list[str], body: str = "") -> dict[str, Any]:
    """PR `n` of a fusion window, merged in 26.8, changing `files`."""
    return {
        "pr_number": n,
        "title": title,
        "closed_at": "2026-08-01 00:00:00",
        "minor_version": "26.8",
        "affected_file_paths": files,
        "cl": "",
        "body": body,
    }


class WindowSource:
    """A tracker whose window holds `rows` (`fail`: the read raises); `calls` keeps each
    window asked for."""

    def __init__(self, rows: list[dict[str, Any]], fail: bool = False) -> None:
        self.rows, self.fail = rows, fail
        self.calls: list[tuple[Any, Any, Any]] = []

    async def window_prs(
        self, org: str, ns: str, versions: list[str], *, before: Any = None, after: Any = None
    ) -> list[dict[str, Any]]:
        self.calls.append((versions, before, after))
        if self.fail:
            raise RuntimeError("down")
        return self.rows
