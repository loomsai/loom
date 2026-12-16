"""code.review_brief: the brief assembles every section from
the ops through one seam, each section carries a verdict, tiers select
sections and a token budget trimmed by whole rows, two builds of the same
inputs serialise byte-identical, and a miss builds once then reads as a
point."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import re
from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest

import server.code.app.review_brief as h
from server.code.api.models_history import CodeSymbolHistoryInput
from server.code.api.models_review import CodeReviewBriefInput, CodeReviewBriefOutput
from server.code.app.index import review_brief as rb
from server.code.app.index import review_brief_build, review_brief_sources
from server.core.errors import caller_text
from server.observability import degradations
from tests.unit import clickhouse_local

pytestmark = pytest.mark.usefixtures("mirror_here")

ORG, NS = "clickhouse", "code-clickhouse"
SHA = "1e93c0a25f177d3a971668e058745a6e8bfe3e2c"
PARENT = "b41b780feecc85780bebca041acda03358719a79"

DIFF = """diff --git a/src/Core/Settings.cpp b/src/Core/Settings.cpp
--- a/src/Core/Settings.cpp
+++ b/src/Core/Settings.cpp
@@ -100,3 +100,3 @@ namespace DB
 x
-    DECLARE(Bool, old_flag, false, R"(old)", 0) \\
+    DECLARE(Bool, new_flag, true, R"(new)", 0) \\
 y
diff --git a/src/Core/SettingsChangesHistory.cpp b/src/Core/SettingsChangesHistory.cpp
--- a/src/Core/SettingsChangesHistory.cpp
+++ b/src/Core/SettingsChangesHistory.cpp
@@ -40,2 +40,3 @@
 {
+    {"new_flag", false, true, "New flag."},
 }
diff --git a/src/Storages/MergeTree/MergeTreeData.cpp b/src/Storages/MergeTree/MergeTreeData.cpp
--- a/src/Storages/MergeTree/MergeTreeData.cpp
+++ b/src/Storages/MergeTree/MergeTreeData.cpp
@@ -500,6 +500,5 @@ void MergeTreeData::loadDataParts()
 a
 b
-    old_call();
-    other();
+    new_call();
 c
 d
diff --git a/tests/queries/0_stateless/03999_new_flag.sql b/tests/queries/0_stateless/03999_new_flag.sql
--- /dev/null
+++ b/tests/queries/0_stateless/03999_new_flag.sql
@@ -0,0 +1,2 @@
+SET max_threads = 1, new_flag = 1;
+SELECT 1;
"""
PATHS = [
    "src/Core/Settings.cpp",
    "src/Core/SettingsChangesHistory.cpp",
    "src/Storages/MergeTree/MergeTreeData.cpp",
    "tests/queries/0_stateless/03999_new_flag.sql",
]


# ---- pure ------------------------------------------------------------------


def test_parse_diff_reads_settings_deleted_runs_and_paths() -> None:
    facts = rb.parse_diff(DIFF)
    assert facts.paths == PATHS
    assert dict(facts.settings) == {
        "old_flag": "declared",
        "new_flag": "declared",
        "max_threads": "test_uses",
    }
    # `-` lines by OLD-side number, folded into runs: Settings.cpp line 101;
    # MergeTreeData.cpp 502-503. The new test file deleted nothing.
    assert facts.deleted == {
        "src/Core/Settings.cpp": [(101, 101)],
        "src/Storages/MergeTree/MergeTreeData.cpp": [(502, 503)],
    }
    # `+` lines by NEW-side number, from the blocks that delete nothing: Settings.cpp and
    # MergeTreeData.cpp replace lines, the other two only insert
    assert facts.added == {
        "src/Core/SettingsChangesHistory.cpp": [(41, 41)],
        "tests/queries/0_stateless/03999_new_flag.sql": [(1, 2)],
    }
    ranges = rb.deleted_ranges(facts, src_only=lambda p: p.endswith(".cpp"))
    assert ranges == [
        ("src/Storages/MergeTree/MergeTreeData.cpp", 502, 503),
        ("src/Core/Settings.cpp", 101, 101),
    ]
    assert rb.source_stems(PATHS) == ["Settings", "SettingsChangesHistory", "MergeTreeData"]


def test_a_reversed_diff_reads_from_the_new_side_and_keys_lines_as_impact_maps_them() -> None:
    """The `+` lines of a block that replaces lines become its `-` lines and go first;
    both headers of a file the diff adds name it; a body line that looks like a header
    (a removed SQL comment) stays a body line."""
    added = "diff --git a/n.cpp b/n.cpp\n--- /dev/null\n+++ b/n.cpp\n@@ -0,0 +1,2 @@\n+a\n+b\n"
    changed = (
        "diff --git a/c.cpp b/c.cpp\n--- a/c.cpp\n+++ b/c.cpp\n"
        "@@ -5,3 +5,2 @@ f()\n x\n-old1\n-old2\n+new\n"
    )
    sql = "diff --git a/q.sql b/q.sql\n--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1 @@\n--- x\n SELECT 1;\n"
    assert rb.reversed_diff(added + changed + sql) == (
        "diff --git a/n.cpp b/n.cpp\n--- a/n.cpp\n+++ b/n.cpp\n@@ -1,2 +0,0 @@\n-a\n-b\n"
        "diff --git a/c.cpp b/c.cpp\n--- a/c.cpp\n+++ b/c.cpp\n"
        "@@ -5,2 +5,3 @@ f()\n x\n-new\n+old1\n+old2\n"
        "diff --git a/q.sql b/q.sql\n--- a/q.sql\n+++ b/q.sql\n@@ -1 +1,2 @@\n+-- x\n SELECT 1;\n"
    )
    # "\\ No newline at end of file" stays after its line, the hunk's last one too
    eof = "--- a/e.cpp\n+++ b/e.cpp\n@@ -1 +1 @@\n-old\n\\ No newline\n+new\n\\ No newline\n"
    assert rb.reversed_diff(eof) == (
        "--- a/e.cpp\n+++ b/e.cpp\n@@ -1 +1 @@\n-new\n\\ No newline\n+old\n\\ No newline\n"
    )


def test_section_verdicts_are_decisions_not_lists() -> None:
    assert rb.paths_verdict([{"path": "tests/a.sql", "class": "test"}]) == "test_only"
    assert rb.paths_verdict([{"path": "docs/a.md", "class": "doc"}]) == "no_src"
    assert (
        rb.paths_verdict([{"path": "src/a.cpp", "class": "src"}, {"path": "t", "class": "test"}])
        == "src"
    )
    assert rb.tests_verdict([]) == "no_subjects"
    assert (
        rb.tests_verdict(
            [
                {"kind": "symbol", "verdict": "covered_by"},
                {"kind": "setting", "verdict": "uncovered"},
            ]
        )
        == "uncovered"
    )
    assert (
        rb.tests_verdict([{"kind": "symbol", "verdict": "covered_by"}, {"kind": "home"}])
        == "covered"
    )
    assert (
        rb.tests_verdict(
            [{"kind": "symbol", "verdict": "covered_by"}, {"kind": "symbol", "verdict": "unknown"}]
        )
        == "partly_covered"
    )
    assert rb.settings_verdict([{"verdict": "known", "randomized_in_ci": True}]) == "randomized"
    assert rb.settings_verdict([{"verdict": "known", "randomized_in_ci": False}]) == "known"
    assert rb.settings_verdict([]) == "none"
    # function-level evidence decides; a fix that only touched the file is a floor
    assert (
        rb.history_verdict([{"verdict": "history", "fix_prs": 2, "named_fix_prs": 1}])
        == "regressions"
    )
    assert rb.history_verdict([{"verdict": "history", "fix_prs": 0, "reverts": 1}]) == "regressions"
    assert (
        rb.history_verdict([{"verdict": "history", "fix_prs": 2, "named_fix_prs": 0}])
        == "file_fixes"
    )
    assert (
        rb.history_verdict(
            [{"verdict": "no_history", "fix_prs": 0, "reverts": 0, "caused_issues": 0}]
        )
        == "clean"
    )
    assert rb.history_verdict([{"verdict": "unknown"}]) == "unknown"
    assert rb.blame_verdict([], ranges=0) == "no_deleted_lines"
    assert rb.blame_verdict([{"latest_pr": 7, "candidates": [{}]}], ranges=1) == "candidates"


def test_the_brief_verdict_is_read_off_the_section_verdicts() -> None:
    def secs(**v: Any) -> dict[str, dict[str, Any]]:
        """Settled sections; a keyword names a verdict, or (verdict, causes)."""
        base: dict[str, Any] = {
            "paths": "src",
            "symbols": "touched",
            "tests": "covered",
            "history": "clean",
            "settings": "none",
            "rationale": "none",
        }
        out = {}
        for n, x in (base | v).items():
            verdict, causes = x if isinstance(x, tuple) else (x, [])
            out[n] = {"verdict": verdict, "causes": causes, "rows": []}
        return out

    assert rb.brief_verdict(secs()) == ("covered_no_gaps", [])
    assert rb.brief_verdict(secs(history="file_fixes", settings="known", rationale="clear")) == (
        "covered_no_gaps",
        [],
    )
    # a claim, of a function or a setting, covered by a co-changed test file alone is a
    # lead the brief does not settle on; its cause follows the section's own
    claims = [
        {"kind": kind, "verdict": "covered_by", "strongest_tier": tier}
        for kind, tier in (
            ("symbol", "executed"),
            ("symbol", "exact_scoped"),
            ("symbol", "pr_cooccurrence"),
            ("setting", "pr_cooccurrence"),
        )
    ]
    # the test home's row is advice, never a claim
    home = {"kind": "home", "verdict": "add_case_to", "home": "02994_parts.sql"}
    brief = secs(settings="known")
    brief["tests"]["rows"] = [*claims, home]
    assert rb.brief_verdict(brief) == ("unsettled", ["tests:cooccurrence_only:2"])
    # a claim that did not decide keeps its tier, and its section verdict names it instead
    undecided = {"kind": "symbol", "verdict": "unknown", "strongest_tier": "pr_cooccurrence"}
    brief = secs(tests="partly_covered")
    brief["tests"]["rows"] = [claims[0], undecided]
    assert rb.brief_verdict(brief) == ("unsettled", ["tests:partly_covered"])
    brief = secs(tests=("covered", ["not_claimed:1"]), history=("clean", ["not_read:1"]))
    brief["rationale"]["verdict"] = ""
    brief["tests"]["rows"] = claims
    assert rb.brief_verdict(brief) == (
        "unsettled",
        [
            "tests:not_claimed:1",
            "tests:cooccurrence_only:2",
            "history:not_read:1",
            "rationale:not_requested",
        ],
    )
    brief = secs()
    brief["tests"]["rows"] = [*claims[:2], home]
    assert rb.brief_verdict(brief) == ("covered_no_gaps", [])
    # a gap answers first, then the claims that rest on a co-change
    brief = secs(tests="uncovered")
    brief["tests"]["rows"] = [*claims, {"kind": "symbol", "verdict": "uncovered"}]
    assert rb.brief_verdict(brief) == ("gaps", ["uncovered_symbol", "tests:cooccurrence_only:2"])
    # every gap is named first; what the brief did not read in full follows the gaps, in
    # the order the sections hold it
    assert rb.brief_verdict(
        secs(
            paths="no_paths",
            symbols=("touched", ["not_read:46", "unmapped_changes", "index_error:1"]),
            tests=("uncovered", ["coverage_claim:TimeoutError"]),
            history="regressions",
            settings="randomized",
            rationale="check",
        )
    ) == (
        "gaps",
        [
            "uncovered_symbol",
            "symbol_with_regressions",
            "randomized_setting",
            "rationale_check",
            "paths:no_paths",
            "symbols:not_read:46",
            "symbols:unmapped_changes",
            "symbols:index_error:1",
            "tests:coverage_claim:TimeoutError",
        ],
    )
    assert rb.brief_verdict(secs(paths="test_only", tests="no_subjects")) == (
        "no_source_change",
        [],
    )
    assert rb.brief_verdict(secs(paths="no_src", rationale="")) == ("no_source_change", [])
    # what the brief is of was not read: before `no_source_change`
    assert rb.brief_verdict(secs(paths="no_paths", symbols="no_indexed_paths")) == (
        "unsettled",
        ["paths:no_paths"],
    )
    raised = secs(symbols=("unknown", ["code.impact:TimeoutError"]))
    raised["symbols"]["failed"] = ["code.impact:TimeoutError"]
    assert rb.brief_verdict(raised) == (
        "unsettled",
        ["symbols:unknown", "symbols:code.impact:TimeoutError"],
    )
    # a changed source line impact mapped to no function: its check did not run
    assert rb.brief_verdict(secs(symbols=("touched", ["unmapped_changes"]))) == (
        "unsettled",
        ["symbols:unmapped_changes"],
    )
    # what impact did not read of the PR
    assert rb.brief_verdict(secs(paths=("src", ["diff_cut", "not_read:11"]))) == (
        "unsettled",
        ["paths:diff_cut", "paths:not_read:11"],
    )
    assert rb.brief_verdict(secs(paths="no_src", symbols="not_covered")) == (
        "unsettled",
        ["symbols:not_covered"],
    )
    assert rb.brief_verdict(secs(paths=("src", ["diff_unread"]))) == (
        "unsettled",
        ["paths:diff_unread"],
    )
    assert rb.brief_verdict(secs(symbols=("touched", ["treesitter_only", "not_read:4"]))) == (
        "unsettled",
        ["symbols:not_read:4"],
    )
    assert rb.brief_verdict(secs(), overlay_note="2 changed file(s) not reached") == (
        "unsettled",
        ["overlay:partial"],
    )
    # an open brief whose overlay was off holds the base's functions alone
    for note, cause in (
        ("no_merge_base", "overlay:no_merge_base"),
        ("no_git_mirror: the mirror is still cloning", "overlay:no_git_mirror"),
        ("error", "overlay:error"),
    ):
        assert rb.brief_verdict(secs(), overlay_note=note) == ("unsettled", [cause])
    # a brief stored before its caps and failed reads were recorded cannot settle
    assert rb.brief_verdict(secs(), version=1) == ("unsettled", ["brief:v1"])
    assert rb.brief_verdict(secs(tests="uncovered"), version=1) == (
        "gaps",
        ["uncovered_symbol", "brief:v1"],
    )
    # a check that raised, was cut or did not run is open: never `nothing_to_check`
    assert rb.brief_verdict(secs(tests=("no_subjects", ["coverage_claim:TimeoutError"]))) == (
        "unsettled",
        ["tests:coverage_claim:TimeoutError"],
    )
    assert rb.brief_verdict(
        secs(
            tests=("covered", ["not_claimed:1"]),
            history=("no_symbols", ["symbol_history:TimeoutError"]),
            settings=("none", ["setting_facts:RuntimeError"]),
        )
    ) == (
        "unsettled",
        [
            "tests:not_claimed:1",
            "history:symbol_history:TimeoutError",
            "settings:setting_facts:RuntimeError",
        ],
    )
    assert rb.brief_verdict(secs(rationale="unknown")) == ("unsettled", ["rationale:unknown"])
    assert rb.brief_verdict(secs(rationale="")) == ("unsettled", ["rationale:not_requested"])
    assert rb.brief_verdict(secs(tests="partly_covered", history="unknown")) == (
        "unsettled",
        ["tests:partly_covered", "history:unknown"],
    )
    # no claim: collapsed wiring decides nothing, its rows are claimed as any other
    wiring = secs(tests="no_subjects", history="no_symbols")
    wiring["symbols"]["collapsed"] = {"registration": 1}
    assert rb.brief_verdict(wiring) == ("unsettled", ["symbols:touched"])
    # every hunk outside a function: impact names the lines it mapped to none, and when
    # the brief finds each without behaviour of its own the cause is gone
    unmapped = secs(
        symbols=("no_seeds_in_hunks", ["unmapped_changes"]),
        tests="no_subjects",
        history="no_symbols",
    )
    assert rb.brief_verdict(unmapped) == ("unsettled", ["symbols:unmapped_changes"])
    inert = secs(symbols="no_seeds_in_hunks", tests="no_subjects", history="no_symbols")
    assert rb.brief_verdict(inert) == ("nothing_to_check", [])
    # a change only in a language the call graph is not built for
    assert rb.brief_verdict(
        secs(symbols="no_indexed_paths", tests="no_subjects", history="no_symbols")
    ) == ("unsettled", ["symbols:no_indexed_paths"])
    # the wire's values are the five, and '' when no brief was found
    from typing import get_args

    from server.code.api.models_review import CodeReviewBriefOutput

    wire = get_args(CodeReviewBriefOutput.model_fields["verdict"].annotation)
    assert set(wire) == {"", *rb.BRIEF_VERDICTS}


def test_wiring_kinds_are_the_index_name_rules() -> None:
    cpp = "src/Functions/getMacro.cpp"
    assert rb.wiring_kind("DB::REGISTER_FUNCTION", lines=12, path=cpp) == "registration"
    assert rb.wiring_kind("DB::registerStorageMergeTree", lines=40, path=cpp) == "registration"
    # the registry convention is C++'s: a Python `registerHandler` is a function
    assert rb.wiring_kind("pkg.api.registerHandler", lines=2, path="pkg/api.py") == ""
    assert rb.wiring_kind("DB::FunctionGetMacro::create(ContextPtr)", lines=4, path=cpp) == (
        "factory"
    )
    assert rb.wiring_kind("DB::FunctionGetMacro::FunctionGetMacro", lines=3, path=cpp) == (
        "constructor"
    )
    assert rb.wiring_kind("pkg::mod::Widget::__init__", lines=5, path="pkg/mod.py") == (
        "constructor"
    )
    assert rb.wiring_kind("DB::FunctionGetMacro::isDeterministic", lines=1, path=cpp) == (
        "one_line"
    )
    # a function of more lines, or of an extent the index does not hold, is not wiring
    assert rb.wiring_kind("DB::FunctionGetMacro::isDeterministic", lines=0, path=cpp) == ""
    assert rb.wiring_kind("DB::FunctionGetMacro::executeImpl", lines=30, path=cpp) == ""
    assert rb.wiring_kind("DB::Widget::~Widget", lines=3, path=cpp) == ""
    # the compiler tier's file-local scope and the parser's name agree on class and member
    anon = "DB::$anonymous_namespace_src/Functions/getMacro.cpp::FunctionGetMacro::create(int)"
    assert rb.class_member(anon) == rb.class_member("DB::FunctionGetMacro::create")
    assert rb.class_member("main") == ("", "main")


def test_tiers_select_sections_and_budget_trims_whole_rows_largest_first() -> None:
    assert rb.tier_sections("trivial", []) == ["paths", "symbols", "do_not_flag"]
    # `risk` and `rationale` ride the standard tier when the payload has them
    assert rb.tier_sections("standard", []) == [
        "paths",
        "symbols",
        "tests",
        "settings",
        "history",
        "risk",
        "do_not_flag",
        "rationale",
    ]
    assert rb.tier_sections("standard", [], present={"paths", "symbols"}) == [
        "paths",
        "symbols",
        "tests",
        "settings",
        "history",
        "do_not_flag",
    ]
    assert rb.tier_sections("full", []) == list(rb.SERVED_ORDER)
    assert rb.tier_sections("standard", ["blame", "tests", "nonsense"]) == ["tests"]
    assert rb.tier_sections("bogus", []) == rb.tier_sections("standard", [])

    big = [
        {"qualified_name": f"DB::f{i}", "path": "src/a.cpp", "callers_hop1": 10 - i}
        for i in range(10)
    ]
    small = [{"path": "src/a.cpp", "class": "src"}]
    sections = {
        "paths": rb.section(rb.SERVED, verdict="src", epistemic="exact", rows=small),
        "symbols": rb.section(rb.SERVED, verdict="touched", epistemic="lower_bound", rows=big),
        "do_not_flag": rb.section(rb.NOT_BUILT),
    }
    full_tokens = sum(s["tokens"] for s in sections.values())
    out, used = rb.apply_budget(sections, ["paths", "symbols", "do_not_flag"], full_tokens)
    assert used == full_tokens and not any(s["truncated"] for s in out.values())
    out, used = rb.apply_budget(sections, ["paths", "symbols", "do_not_flag"], 60)
    assert used <= 60
    assert out["symbols"]["truncated"] and out["symbols"]["verdict"] == "touched"
    assert out["symbols"]["rows_total"] == 10 and len(out["symbols"]["rows"]) < 10
    # rows come off the END of the largest section: the top callers survive
    assert out["symbols"]["rows"][0]["qualified_name"] == "DB::f0"
    assert out["paths"]["rows"] == small and not out["paths"]["truncated"]
    # the original payload is untouched
    assert len(sections["symbols"]["rows"]) == 10
    # a budget too small for even one row keeps every verdict
    out, used = rb.apply_budget(sections, ["paths", "symbols"], 1)
    assert out["symbols"]["rows"] == [] and out["symbols"]["verdict"] == "touched"
    assert out["paths"]["rows"] == [] and out["paths"]["verdict"] == "src"


# ---- assembly through the op seam -----------------------------------------


async def _file_rows(paths: list[str]) -> dict[str, dict[str, Any]]:
    """`file_rows_for_paths` of an index that holds every path, by the language the
    ingest detects from it."""
    from server.code.app.index.ingest_parse import detect_lang

    return {p: {"lang": detect_lang(p, b""), "index_error": ""} for p in paths}


class _Repo:
    def __init__(self) -> None:
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.state = {"git_head": SHA}

    async def file_rows_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, dict[str, Any]]:
        return await _file_rows(paths)

    async def functions_for_paths(
        self, org: str, ns: str, paths: list[str], *, limit: int = 400, **_kw
    ) -> list[dict[str, Any]]:
        return [
            {
                "symbol_id": "s-load",
                "path": "src/Storages/MergeTree/MergeTreeData.cpp",
                "qualified_name": "DB::MergeTreeData::loadDataParts",
                "tier": "treesitter",
            },
            {
                "symbol_id": "s-load-scip",
                "path": "src/Storages/MergeTree/MergeTreeData.cpp",
                "qualified_name": "DB::MergeTreeData::loadDataParts",
                "tier": "scip",
            },
            {
                "symbol_id": "s-other",
                "path": "src/Core/Settings.cpp",
                "qualified_name": "DB::Settings::dump",
                "tier": "treesitter",
            },
            # the function whose table the PR adds a row to; impact touches none
            {
                "symbol_id": "s-history",
                "path": "src/Core/SettingsChangesHistory.cpp",
                "qualified_name": "DB::getSettingsChangesHistory",
                "tier": "treesitter",
            },
        ]

    async def caller_counts(
        self, org: str, ns: str, ids: dict[str, str]
    ) -> dict[str, dict[str, int]]:
        assert set(ids) == {"s-load-scip", "s-other"}  # the touched rows' own ids
        # The count comes with how many sites are registration functions
        return {"s-load-scip": {"call_sites": 7, "registration": 2}}

    async def symbol_stats(self, org: str, ns: str, ids: list[str]) -> dict[str, dict[str, Any]]:
        # the row shape CodeRepo.symbol_stats serves (fan_in_calls /
        # fan_in_nontest); there is no `fan_in` key
        return {
            "s-load-scip": {
                "symbol_id": "s-load-scip",
                "fan_in_calls": 40,
                "fan_in_nontest": 31,
                # the most any definition of the name has: an overload's here
                "fan_in_name": 45,
            }
        }

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted.append((table, rows))


def _impact_out() -> dict[str, Any]:
    return {
        "touched_symbols": [
            {
                "qualified_name": "DB::Settings::dump",
                "path": "src/Core/Settings.cpp",
                "start_line": 90,
                "end_line": 120,
                "tier": "treesitter",
                "symbol_id": "s-other",
                "via": "span",
            },
            {
                "qualified_name": "DB::MergeTreeData::loadDataParts",
                "path": "src/Storages/MergeTree/MergeTreeData.cpp",
                "start_line": 480,
                "end_line": 560,
                "tier": "scip",
                "symbol_id": "s-load-scip",
                "via": "header",
            },
        ],
        "by_hop_counts": {1: 7},
        "verdict": "",
        "epistemic": "lower_bound",
        "causes": ["treesitter_only"],
        "paths_seen": [
            {"path": p, "class": "test" if p.startswith("tests/") else "src"} for p in PATHS
        ],
    }


class _Calls:
    """Canned op outputs keyed by op; records every call body."""

    def __init__(
        self,
        *,
        fail: set[str] = frozenset(),
        history_fixes: int = 1,
        error: type[Exception] = RuntimeError,
    ) -> None:
        # one touched function has a fix PR that names it; the other only file-level fixes
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail = set(fail)
        self.error = error
        self.history_fixes = history_fixes

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((op, body))
        if op in self.fail:
            raise self.error(f"{op} down")
        assert body["org"] == ORG and body["namespace"] == NS
        if op == "code.impact":
            return _impact_out()
        if op == "code.coverage_claim":
            subject = body.get("symbol") or body.get("setting")
            covered = subject == "DB::MergeTreeData::loadDataParts"
            # the claim's shape: every tier's tests, the strongest first, and a total that
            # counts the grep of a bare name too
            return {
                "verdict": "covered_by" if covered else "uncovered",
                "strongest_tier": "exact_scoped" if covered else "",
                "tests": [
                    {
                        "test_path": "tests/queries/0_stateless/02994_parts.sql",
                        "tier": "exact_scoped",
                    },
                    {"test_path": "tests/integration/test_parts/test.py", "tier": "exact_scoped"},
                    {
                        "test_path": "tests/integration/test_create/test.py",
                        "tier": "short_name_grep",
                    },
                ]
                if covered
                else [],
                "tests_total": 4523 if covered else 0,
                "epistemic": "lower_bound",
            }
        if op == "code.test_gate":
            # the gate's shape: the must_run row first, four leads, six more cut
            lead = {"why": "test_map", "evidence": "test map", "run_unknown": False}
            return {
                "tests": [
                    {
                        "test_path": "tests/integration/test_parts/test.py",
                        "why": "static_call",
                        "evidence": "test_load reaches the change in 1 hop(s)",
                        "run": "pytest tests/integration/test_parts",
                        "run_unknown": False,
                        "must_run": True,
                    },
                    {
                        **lead,
                        "test_path": "tests/integration/test_parts/configs/parts.xml",
                        "run": "pytest tests/integration/test_parts",
                        "must_run": False,
                    },
                    *(
                        {
                            **lead,
                            "test_path": f"tests/unit/test_{n}.py",
                            "run": f"pytest tests/unit/test_{n}.py",
                            "must_run": False,
                        }
                        for n in ("a", "b", "c")
                    ),
                ],
                "tests_total": 5,
                "must_run_total": 1,
                "tests_unnamed": 6,
                "tests_capped": False,
                # as the gate reads them: the files sent, then the files the diff changes on
                # its new side (a deleted file has none)
                "changed_files": list(
                    dict.fromkeys(
                        [
                            *body["files"],
                            *re.findall(r"^\+\+\+ b/(\S+)$", body["diff"], flags=re.M),
                        ]
                    )
                )[:200],
            }
        if op == "code.test_home":
            return {
                "verdict": "add_case_to",
                "home": "tests/queries/0_stateless/02994_parts.sql",
                "candidates": [{"path": "tests/queries/0_stateless/02994_parts.sql"}],
                "parts": ["stem:MergeTreeData", "setting:new_flag"],
                "next_free_stateless_number": 4000,
            }
        if op == "code.setting_facts":
            name = body["name"]
            return {
                "verdict": "known",
                "tier": "production",
                "randomized_in_ci": {"randomized": name == "max_threads", "sampler": "lambda: 1"}
                if name == "max_threads"
                else {"randomized": False},
                "history": [{"version": "26.9", "old": "false", "new": "true"}]
                if name == "new_flag"
                else [],
                "tests_total": 12,
            }
        if op == "code.symbol_history":
            # read as `path:name`, the PR's own definition
            named = 1 if body["name"].endswith(":DB::MergeTreeData::loadDataParts") else 0
            return {
                "verdict": "history",
                "summary": {
                    "prs_total": 9,
                    "fix_prs": self.history_fixes,
                    "named_fix_prs": named,
                    "reverts": 0,
                    "caused_issues": [],
                    "open_issues_naming": 0,
                    "last_touched": "2026-09-01",
                },
                "regression_prs": [{"pr_number": 117000, "kinds": ["fix"]}] if named else [],
                "tracker_namespace": "",
                "tracker_unavailable": False,
            }
        if op == "code.blame_range":
            assert body["to_sha"] == PARENT
            return {
                "verdict": "candidates",
                "epistemic": "exact",
                "latest_pr": 118000,
                "candidates": [
                    {
                        "pr_number": 118000,
                        "title": "Refactor loading",
                        "merged_at": "2026-08-30T10:00:00Z",
                        "lines_blamed": 2,
                    }
                ],
                "causes": [],
            }
        raise AssertionError(op)


async def _tracker_served(
    org: str, ns: str, pr: int, syms: list[dict[str, Any]]
) -> tuple[str, list[dict[str, Any]]]:
    return rb.SERVED, [{"kind": "pr", "number": pr, "line": f"PR #{pr} fixes #1", "fixes": [1]}]


async def _tracker_not_bound(
    org: str, ns: str, pr: int, syms: list[dict[str, Any]]
) -> tuple[str, list[dict[str, Any]]]:
    return rb.NOT_BOUND, []


def _inputs() -> rb.BriefInputs:
    return rb.BriefInputs(
        org=ORG,
        ns=NS,
        pr_number=117354,
        merge_sha=SHA,
        title="Fix wrong ILIKE results (#117354)",
        changed_paths=PATHS,
        diff=DIFF,
        diff_unread=False,
        parent_sha=PARENT,
        indexed_commit=SHA,
        path_prefixes=("src/", "tests/"),
    )


def _fixed_now() -> datetime:
    return datetime(2026, 9, 15, 20, 0, 0, tzinfo=UTC)


class _ImpactCalls(_Calls):
    """`_Calls` whose impact answer carries `extra` too."""

    def __init__(self, **extra: Any) -> None:
        super().__init__()
        self.extra = extra

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        out = await super().__call__(op, body)
        return {**out, **self.extra} if op == "code.impact" else out


@pytest.mark.asyncio
async def test_a_merge_whose_diff_git_read_empty_does_not_settle_on_whole_files() -> None:
    """A merge whose changes were on its branch already changed no line: impact is sent
    none of its files, which it would seed whole, the test gate is not called, and the
    brief answers `unsettled` with `paths:diff_empty`, never `gaps` on functions the merge
    did not touch."""
    inp = dataclasses.replace(_inputs(), diff="")
    assert inp.diff_empty and not dataclasses.replace(inp, diff_unread=True).diff_empty
    # what impact answers a request with no file and no diff
    calls = _ImpactCalls(touched_symbols=[], verdict="no_match")
    payload = await review_brief_build.build_brief(
        inp, call=calls, repo=_Repo(), tracker_rows=_tracker_not_bound, now=_fixed_now
    )
    secs = payload["sections"]
    assert secs["paths"]["causes"] == ["diff_empty"] and rb.failed_reads(secs) == []
    impact = next(body for op, body in calls.calls if op == "code.impact")
    assert impact["files"] == [] and impact["diff"] == ""
    # the test gate would list the tests of every function of the files too
    assert all(op != "code.test_gate" for op, _ in calls.calls)
    # with the rationale settled too, so only the sections built here decide
    got, why = rb.brief_verdict({**secs, rb.RATIONALE: {"verdict": "none"}})
    assert got == "unsettled" and "paths:diff_empty" in why


@pytest.mark.asyncio
async def test_a_merge_whose_diff_git_could_not_read_sends_impact_its_files() -> None:
    """A diff git could not read is not an empty one: impact is sent the PR's files, and
    the paths section names `diff_unread`, not `diff_empty`."""
    inp = dataclasses.replace(_inputs(), diff="", diff_unread=True)
    calls = _ImpactCalls()
    payload = await review_brief_build.build_brief(
        inp, call=calls, repo=_Repo(), tracker_rows=_tracker_not_bound, now=_fixed_now
    )
    secs = payload["sections"]
    assert secs["paths"]["causes"] == ["diff_unread"]
    impact = next(body for op, body in calls.calls if op == "code.impact")
    assert impact["files"] == PATHS[: rb.SEED_FILES] and impact["diff"] == ""


@pytest.mark.asyncio
async def test_a_placement_held_back_for_a_re_extraction_is_a_failed_read() -> None:
    """While the namespace's rows are re-extracted impact places no line: the brief is
    served unsettled and not stored, so a read after the re-extraction places them."""
    payload = await review_brief_build.build_brief(
        _inputs(),
        call=_ImpactCalls(causes=["unmapped_changes", "placement_pending"]),
        repo=_Repo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    secs = payload["sections"]
    assert rb.failed_reads(secs) == [
        "symbols:code.impact:placement_pending",
        "history:code.impact:placement_pending",
    ]
    assert "placement_pending" not in secs["symbols"]["causes"]
    verdict, why = rb.brief_verdict({n: secs[n] for n in ("paths", "symbols")})
    assert verdict == "unsettled" and "symbols:unmapped_changes" in why


@pytest.mark.asyncio
async def test_a_held_placement_that_touched_nothing_has_a_failed_history() -> None:
    """A held placement places no line, so impact returns no touched function: the touched
    definitions are unknown, and the history is failed, not `no_symbols`."""
    payload = await review_brief_build.build_brief(
        _inputs(),
        call=_ImpactCalls(causes=["placement_pending"], touched_symbols=[]),
        repo=_Repo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    hist = payload["sections"]["history"]
    assert (hist["status"], hist["verdict"]) == (rb.FAILED, "unknown")
    assert hist["failed"] == ["code.impact:placement_pending"]


@pytest.mark.parametrize(
    ("causes", "failed"),
    [
        # left out as every build leaves it (past the size cap, absent at the commit)
        (["new_side_unread"], []),
        (
            ["new_side_unread", "new_side_failed"],
            ["symbols:code.impact:new_side_failed", "history:code.impact:new_side_failed"],
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_new_side_impact_failed_to_read_is_a_failed_read(
    causes: list[str], failed: list[str]
) -> None:
    """A changed file whose new side impact did not read leaves the brief unsettled; one
    whose read failed is a read that raised, so the brief is served and not stored, and
    the next read builds it again."""
    payload = await review_brief_build.build_brief(
        _inputs(),
        call=_ImpactCalls(causes=causes),
        repo=_Repo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    secs = payload["sections"]
    assert rb.failed_reads(secs) == failed
    # the records of the functions impact returned are served beside the failed read
    assert secs["history"]["status"] == rb.SERVED and secs["history"]["rows"]
    # the brief's gaps aside, which settle it first
    verdict, why = rb.brief_verdict({n: secs[n] for n in ("paths", "symbols")})
    assert verdict == "unsettled" and "symbols:new_side_unread" in why
    assert ("symbols:code.impact:new_side_failed" in why) is bool(failed)


_LIMITS = "1 changed file(s) whose parse ran past its limits"


@pytest.mark.parametrize(
    ("overlay_head", "overlay_note", "note"),
    [
        ("a" * 40, "", ""),
        ("b" * 40, "", "head moved: bbbbbbbbbbbb"),
        ("a" * 40, _LIMITS, _LIMITS),
        # a note of a parse past its limits hides no push
        ("b" * 40, _LIMITS, f"{_LIMITS}; head moved: bbbbbbbbbbbb"),
    ],
)
@pytest.mark.asyncio
async def test_an_overlay_of_another_head_than_the_open_briefs_diff_is_partial(
    overlay_head: str, overlay_note: str, note: str
) -> None:
    """The open brief reads its diff at its head and impact's overlay reads the PR's head
    again: a push between the two is a partial overlay, which is not stored, whatever
    else the overlay's note says."""
    from server.code.app.index.pr_overlay import note_may_change

    inp = dataclasses.replace(_inputs(), open=True, head_sha="a" * 40)
    calls = _ImpactCalls(overlay=True, overlay_head_sha=overlay_head, overlay_note=overlay_note)
    payload = await review_brief_build.build_brief(
        inp, call=calls, repo=_Repo(), tracker_rows=_tracker_not_bound, now=_fixed_now
    )
    assert payload.get("overlay_note", "") == note
    assert note_may_change(note) is (overlay_head != inp.head_sha)
    secs = {n: payload["sections"][n] for n in ("paths", "symbols")}  # its gaps aside
    _, why = rb.brief_verdict(secs, overlay_note=note)
    assert ("overlay:partial" in why) is bool(note)


@pytest.mark.asyncio
async def test_build_assembles_every_section_with_verdicts_and_decisions() -> None:
    calls = _Calls()
    payload = await review_brief_build.build_brief(
        _inputs(), call=calls, repo=_Repo(), tracker_rows=_tracker_served, now=_fixed_now
    )
    secs = payload["sections"]
    assert list(secs) == list(rb.SECTION_ORDER)
    for name in rb.SECTION_ORDER:
        assert {
            "status",
            "verdict",
            "epistemic",
            "causes",
            "rows",
            "rows_total",
            "tokens",
            "truncated",
        } <= set(secs[name])
    # paths: the classes from impact's paths_seen; not test-only
    assert secs["paths"]["verdict"] == "src" and secs["paths"]["epistemic"] == "exact"
    # symbols: most-called first, decorated with hop-1 call sites
    rows = secs["symbols"]["rows"]
    assert [r["qualified_name"] for r in rows] == [
        "DB::MergeTreeData::loadDataParts",
        "DB::Settings::dump",
    ]
    assert rows[0]["callers_hop1"] == 7 and rows[1]["callers_hop1"] == 0
    # The registration share rides only where there is one
    assert rows[0]["callers_registration"] == 2 and "callers_registration" not in rows[1]
    assert rows[0]["fan_in"] == 40 and rows[0]["fan_in_nontest"] == 31 and rows[1]["fan_in"] == 0
    # the name's count rides only where it is larger than the row's own
    assert rows[0]["fan_in_name"] == 45 and "fan_in_name" not in rows[1]
    assert secs["symbols"]["verdict"] == "touched" and secs["symbols"]["causes"] == [
        "treesitter_only"
    ]
    # tests: the tests to run first, a claim per symbol and per setting, then the home;
    # Settings::dump is uncovered
    first = secs["tests"]["rows"][0]
    assert first["kind"] == "run_first" and "cut" not in first
    # the integration test's config is under its test, the one tied to the change; the three
    # leads it names and the six it cut are left out
    assert [t["test_path"] for t in first["tests"]] == ["tests/integration/test_parts/test.py"]
    assert first["tests"][0] == {
        "test_path": "tests/integration/test_parts/test.py",
        "run": "pytest tests/integration/test_parts",
        "run_unknown": False,
        "why": "static_call",
        "evidence": "test_load reaches the change in 1 hop(s)",
        "test_paths": [
            "tests/integration/test_parts/test.py",
            "tests/integration/test_parts/configs/parts.xml",
        ],
        "test_paths_total": 2,
    }
    assert (first["must_run_left_out"], first["others_left_out"]) == (0, 9)
    assert first["note"] == (
        "1 test(s) tied to the change; 9 other test file(s) left out: code.test_gate lists or counts them"
    )
    gate_body = next(b for op, b in calls.calls if op == "code.test_gate")
    # read from the merge commit, which the index holds, as impact reads it
    assert (
        gate_body["diff"] == rb.reversed_diff(DIFF)
        and "src/Core/Settings.cpp" in gate_body["files"]
    )
    kinds = [(r["kind"], r.get("subject")) for r in secs["tests"]["rows"][1:]]
    assert ("symbol", "DB::MergeTreeData::loadDataParts") in kinds and (
        "setting",
        "new_flag",
    ) in kinds
    assert kinds[-1][0] == "home" and secs["tests"]["rows"][-1]["home"].endswith("02994_parts.sql")
    assert secs["tests"]["verdict"] == "uncovered"
    # a claim row keeps its strongest tier and that tier's tests by path; the grep total
    # of every tier is not carried
    claim = secs["tests"]["rows"][1:][kinds.index(("symbol", "DB::MergeTreeData::loadDataParts"))]
    assert claim["strongest_tier"] == "exact_scoped" and claim["tests_at_tier"] == 2
    assert claim["tests"] == [
        "tests/queries/0_stateless/02994_parts.sql",
        "tests/integration/test_parts/test.py",
    ]
    assert "tests_total" not in claim
    assert "collapsed" not in secs["symbols"]
    # settings: the three names the diff touched; max_threads randomized in CI decides
    names = {r["name"]: r for r in secs["settings"]["rows"]}
    assert set(names) == {"old_flag", "new_flag", "max_threads"}
    assert names["new_flag"]["last_change"] == "26.9" and names["new_flag"]["history_entries"] == 1
    assert (
        names["max_threads"]["randomized_in_ci"] is True
        and names["max_threads"]["source"] == "test_uses"
    )
    assert secs["settings"]["verdict"] == "randomized"
    # history: one row per touched function, the one with function-level
    # evidence first; a fix PR naming a touched function = regressions
    assert secs["history"]["verdict"] == "regressions"
    assert secs["history"]["rows"][0]["qualified_name"] == "DB::MergeTreeData::loadDataParts"
    assert secs["history"]["rows"][0]["named_fix_prs"] == 1
    # the row that makes `regressions` names the PRs behind its counts; a clean one does not
    assert secs["history"]["rows"][0]["regression_prs"] == [{"pr_number": 117000, "kinds": ["fix"]}]
    assert "regression_prs" not in secs["history"]["rows"][1]
    assert {r["qualified_name"] for r in secs["history"]["rows"]} == {
        "DB::MergeTreeData::loadDataParts",
        "DB::Settings::dump",
    }
    # blame: the deleted runs at the parent, largest first; exact when blame ran
    assert [(r["path"], r["start"], r["end"]) for r in secs["blame"]["rows"]] == [
        ("src/Storages/MergeTree/MergeTreeData.cpp", 502, 503),
        ("src/Core/Settings.cpp", 101, 101),
    ]
    assert secs["blame"]["verdict"] == "candidates" and secs["blame"]["epistemic"] == "exact"
    assert secs["blame"]["rows"][0]["candidates"][0]["merged_at"] == "2026-08-30"
    # qa served through the pack's shared reader; do_not_flag reserved
    assert secs["tracker"]["status"] == rb.SERVED and secs["tracker"]["verdict"] == "record"
    assert secs["do_not_flag"]["status"] == rb.NOT_BUILT and secs["do_not_flag"]["rows"] == []
    assert payload["decisions"] == {
        "test_only": False,
        "symbol_with_regressions": True,
        "uncovered_symbol": True,
        "randomized_setting": True,
        "deleted_lines_blamed": True,
    }
    assert payload["built_at"] == "2026-09-15T20:00:00Z" and payload["indexed_commit"] == SHA
    # the fan-outs are bounded and go through the ops, never a second impact
    ops = [op for op, _ in calls.calls]
    assert ops.count("code.impact") == 1 and ops.count("code.test_home") == 1
    assert ops.count("code.coverage_claim") == 2 + 3 and ops.count("code.setting_facts") == 3
    assert ops.count("code.symbol_history") == 2 and ops.count("code.blame_range") == 2
    # a merged PR's diff goes to impact read from the merge commit, which the index holds
    impact_body = calls.calls[0][1]
    assert impact_body["depth"] == 1 and impact_body["files"] == PATHS
    assert impact_body["diff"] == rb.reversed_diff(DIFF)


@pytest.mark.asyncio
async def test_a_hubs_history_is_read_after_the_others_and_its_row_ranks_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At a threshold of 45, loadDataParts' name fan-in (45; its own 31) makes it a hub:
    read after Settings::dump although it has more hop-1 callers, and, its record tracing
    no issue and no blamed line, ranked last. Past the cap it is not read."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_symbol_uses_hub_fan_in", 45)
    calls = _Calls()
    payload = await review_brief_build.build_brief(
        _inputs(), call=calls, repo=_Repo(), tracker_rows=_tracker_not_bound, now=_fixed_now
    )
    read = [b["name"] for op, b in calls.calls if op == "code.symbol_history"]
    assert [n.rsplit(":", 1)[-1] for n in read] == ["dump", "loadDataParts"]
    rows = payload["sections"]["history"]["rows"]
    assert [(r["qualified_name"], r.get("hub")) for r in rows] == [
        ("DB::Settings::dump", None),
        ("DB::MergeTreeData::loadDataParts", True),
    ]

    monkeypatch.setattr(review_brief_build, "MAX_HISTORY_SYMBOLS", 1)
    calls = _Calls()
    payload = await review_brief_build.build_brief(
        _inputs(), call=calls, repo=_Repo(), tracker_rows=_tracker_not_bound, now=_fixed_now
    )
    read = [b["name"] for op, b in calls.calls if op == "code.symbol_history"]
    assert [n.rsplit(":", 1)[-1] for n in read] == ["dump"]
    assert f"{rb.NOT_READ}:1" in payload["sections"]["history"]["causes"]


class _UncalledFirstRepo(_Repo):
    """Stats rows only for the parser row of loadDataParts: the compiler row read first
    has no callers, so the table holds no row for it."""

    async def symbol_stats(self, org: str, ns: str, ids: list[str]) -> dict[str, dict[str, Any]]:
        assert "s-load" in ids
        return {
            "s-load": {
                "symbol_id": "s-load",
                "fan_in_calls": 9,
                "fan_in_nontest": 9,
                "fan_in_name": 9000,
            }
        }


@pytest.mark.asyncio
async def test_a_name_count_reaches_the_row_through_another_id_of_its_key() -> None:
    payload = await review_brief_build.build_brief(
        _inputs(),
        call=_Calls(),
        repo=_UncalledFirstRepo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    rows = {r["qualified_name"]: r for r in payload["sections"]["symbols"]["rows"]}
    load = rows["DB::MergeTreeData::loadDataParts"]
    assert load["fan_in_nontest"] == 0 and load["fan_in_name"] == 9000
    assert "fan_in_name" not in rows["DB::Settings::dump"]


class _BlamedHistoryCalls(_Calls):
    """`_Calls` whose loadDataParts record names the PR the blame section blames too."""

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        out = await super().__call__(op, body)
        if op == "code.symbol_history" and out["regression_prs"]:
            out["regression_prs"] = [
                *out["regression_prs"],
                {"pr_number": 118000, "kinds": ["fix"]},
            ]
        return out


@pytest.mark.asyncio
async def test_a_history_pr_the_blame_section_blames_carries_its_lines_and_leads() -> None:
    payload = await review_brief_build.build_brief(
        _inputs(),
        call=_BlamedHistoryCalls(),
        repo=_Repo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    row = payload["sections"]["history"]["rows"][0]
    assert row["qualified_name"] == "DB::MergeTreeData::loadDataParts"
    assert row["regression_prs"] == [
        {"pr_number": 118000, "kinds": ["fix"], "lines_blamed": 2},
        {"pr_number": 117000, "kinds": ["fix"]},
    ]


class _CoChangedCalls(_Calls):
    """Every coverage claim is `covered_by` on a test file that changed with the source."""

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        out = await super().__call__(op, body)
        if op == "code.coverage_claim":
            test = {"test_path": "tests/queries/0_stateless/01103_x.sh", "tier": "pr_cooccurrence"}
            out = {**out, "verdict": "covered_by", "strongest_tier": "pr_cooccurrence"}
            out["tests"] = [test]
        return out


@pytest.mark.asyncio
async def test_a_built_brief_whose_claims_rest_on_a_co_change_does_not_settle() -> None:
    payload = await review_brief_build.build_brief(
        _inputs(),
        call=_CoChangedCalls(),
        repo=_Repo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    tests = payload["sections"]["tests"]
    claims = [r for r in tests["rows"] if r["kind"] in ("symbol", "setting")]
    assert claims and tests["verdict"] == "covered"
    settled = {"verdict": "", "causes": [], "rows": []}
    secs = {
        "paths": {**settled, "verdict": "src"},
        "symbols": {**settled, "verdict": "touched"},
        "tests": tests,
        "history": {**settled, "verdict": "clean"},
        "settings": {**settled, "verdict": "none"},
        "rationale": {**settled, "verdict": "none"},
    }
    assert rb.brief_verdict(secs) == ("unsettled", [f"tests:cooccurrence_only:{len(claims)}"])


@pytest.mark.asyncio
async def test_two_builds_serialise_byte_identical_and_a_row_carries_every_column() -> None:
    a = await review_brief_build.build_brief(
        _inputs(), call=_Calls(), repo=_Repo(), tracker_rows=_tracker_not_bound, now=_fixed_now
    )
    b = await review_brief_build.build_brief(
        _inputs(), call=_Calls(), repo=_Repo(), tracker_rows=_tracker_not_bound, now=_fixed_now
    )
    a["build_ms"] = b["build_ms"] = 0  # wall time is the one non-deterministic field
    assert rb.canonical(a) == rb.canonical(b)
    assert rb.canonical(a) == json.dumps(
        a, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert (
        a["sections"]["tracker"]["status"] == rb.NOT_BOUND
        and a["sections"]["tracker"]["verdict"] == "tracker_unavailable"
    )
    row = review_brief_build.brief_row(ORG, NS, a)
    from server.code.store.index import CODE_REVIEW_BRIEF_COLS

    assert set(row) == set(CODE_REVIEW_BRIEF_COLS)
    assert row["pr_number"] == 117354 and row["merge_sha"] == SHA and row["indexed_commit"] == SHA
    assert json.loads(row["payload"]) == a
    # built (served or empty) sections are listed; not_bound qa and not_built do_not_flag are not
    # (an empty `risk` — no stored fit — is built, and listed)
    assert row["sections"] == ["paths", "symbols", "tests", "settings", "history", "blame", "risk"]
    assert row["tokens"] == sum(s["tokens"] for s in a["sections"].values()) and row["tokens"] > 0


class _BusyCalls(_Calls):
    """`_Calls` whose every op first runs 10 statements of 50 ms at once through `client`,
    as the code ops' own reads fan out."""

    def __init__(self, client: Any) -> None:
        super().__init__()
        self.client = client

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        reads = (self.client.query_all(f"SELECT {i}") for i in range(10))
        for out in await asyncio.gather(*reads, return_exceptions=True):
            if isinstance(out, BaseException):  # raised once every read has ended
                raise out
        return await super().__call__(op, body)


@pytest.mark.asyncio
async def test_a_brief_on_a_busy_pool_serves_every_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The brief's fan-out starts more statements at once than the pool holds: they wait for
    the pool's share instead of being refused, so no section fails."""
    from types import SimpleNamespace

    import server.core.ch as ch_mod
    from server.settings import settings

    class _Driver:
        async def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
            await asyncio.sleep(0.05)
            return SimpleNamespace(column_names=("n",), result_rows=[(1,)])

    for key, value in (("ch_pool_maxsize", 8), ("ch_pool_wait_ms", 50), ("ch_timeout_read_s", 30)):
        monkeypatch.setattr(settings, key, value)
    client = ch_mod.CHClient()
    client._client = _Driver()

    async def _build() -> tuple[dict[str, Any], list[str]]:
        with degradations.scoped():
            payload = await review_brief_build.build_brief(
                _inputs(),
                call=_BusyCalls(client),
                repo=_Repo(),
                tracker_rows=_tracker_served,
                now=_fixed_now,
            )
            return payload, degradations.current()

    # about 2 s of statements through a share of 4; a leaked share slot fails at the bound
    payload, notes = await asyncio.wait_for(_build(), timeout=15.0)
    assert notes == []
    assert not [n for n, sec in payload["sections"].items() if sec.get("failed")]
    # the same fan-out outside the share is refused
    monkeypatch.setattr(ch_mod, "bulk_share", contextlib.nullcontext)
    _payload, notes = await _build()
    assert any("(OVERLOADED:" in n for n in notes)


@pytest.mark.asyncio
async def test_a_failing_op_fails_its_section_open_and_the_rest_stand() -> None:
    calls = _Calls(fail={"code.symbol_history", "code.blame_range"})
    payload = await review_brief_build.build_brief(
        _inputs(), call=calls, repo=_Repo(), tracker_rows=_tracker_not_bound, now=_fixed_now
    )
    secs = payload["sections"]
    assert secs["history"]["rows"] == [] and secs["history"]["verdict"] == "no_symbols"
    assert secs["history"]["causes"] == ["symbol_history:RuntimeError"] * 2
    assert secs["blame"]["verdict"] == "unknown" and secs["blame"]["epistemic"] == "lower_bound"
    assert secs["symbols"]["verdict"] == "touched" and secs["tests"]["verdict"] == "uncovered"
    assert payload["decisions"]["symbol_with_regressions"] is False
    # impact itself down: paths classified locally, symbols failed, the rest empty but present
    payload = await review_brief_build.build_brief(
        _inputs(),
        call=_Calls(fail={"code.impact"}),
        repo=_Repo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    secs = payload["sections"]
    assert secs["symbols"]["status"] == rb.FAILED and secs["symbols"]["causes"] == [
        "code.impact:RuntimeError"
    ]
    assert secs["paths"]["status"] == rb.SERVED and {r["class"] for r in secs["paths"]["rows"]} == {
        "src",
        "test",
    }
    # the touched definitions are unknown, not absent: the history names the impact read
    assert (secs["history"]["status"], secs["history"]["verdict"]) == (rb.FAILED, "unknown")
    assert secs["history"]["failed"] == ["code.impact:RuntimeError"]
    assert secs["settings"]["verdict"] == "randomized"  # settings come off the diff, not off impact
    # every claim, record and setting read raised (an exception class of any spelling,
    # `zlib.error`): no subject was checked, so the brief is open on each, never
    # `nothing_to_check`, and each section records the reads that raised
    import zlib

    failing = {"code.coverage_claim", "code.symbol_history", "code.setting_facts"}
    payload = await review_brief_build.build_brief(
        _inputs(),
        call=_Calls(fail=failing, error=zlib.error),
        repo=_Repo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    secs = payload["sections"]
    assert secs["tests"]["verdict"] == "no_subjects"
    assert secs["tests"]["failed"] == ["coverage_claim:error"] * 5
    assert "failed" not in secs["paths"] and "failed" not in secs["blame"]
    assert set(rb.failed_reads(secs)) == {
        "tests:coverage_claim:error",
        "history:symbol_history:error",
        "settings:setting_facts:error",
    }
    assert rb.brief_verdict(secs) == (
        "unsettled",
        [
            "tests:coverage_claim:error",
            "history:symbol_history:error",
            "settings:setting_facts:error",
            "rationale:not_requested",
        ],
    )

    # every read refused its request, as it will on every build: the subjects are left
    # out as a cap leaves them, no read failed, and the brief may be stored
    from server.core.errors import ValidationError

    payload = await review_brief_build.build_brief(
        _inputs(),
        call=_Calls(fail={*failing, "code.blame_range"}, error=ValidationError),
        repo=_Repo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    secs = payload["sections"]
    assert rb.failed_reads(secs) == []
    assert [secs[n]["causes"] for n in ("tests", "history", "settings", "blame")] == [
        ["not_claimed:5"],
        ["not_read:2"],
        ["not_read:3"],
        ["not_read:2"],
    ]
    assert rb.brief_verdict(secs) == (
        "unsettled",
        [
            "tests:not_claimed:5",
            "history:not_read:2",
            "settings:not_read:3",
            "rationale:not_requested",
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op", "kind", "cause"),
    [("code.test_home", "home", "test_home"), ("code.test_gate", "run_first", "test_gate")],
)
async def test_the_test_home_and_the_tests_to_run_first_decide_no_verdict(
    op: str, kind: str, cause: str
) -> None:
    """The test home and the tests to run first are advice: a read of one that raised or was
    refused leaves a settled brief settled, and one that raised keeps the brief unstored."""
    from server.core.errors import ValidationError

    async def build(fail: set[str], error: type[Exception] = RuntimeError) -> dict[str, Any]:
        calls = _WiringCalls(covered=True, repo=_ShiftRepo())
        calls.fail, calls.error = fail, error
        inp = dataclasses.replace(_inputs(), diff=_SHIFT_DIFF, changed_paths=[_SHIFT])
        out = await review_brief_build.build_brief(
            inp, call=calls, repo=_ShiftRepo(), tracker_rows=_tracker_not_bound, now=_fixed_now
        )
        return {**out["sections"], "rationale": {"verdict": "none"}}

    base = await build(set())
    assert rb.brief_verdict(base) == ("covered_no_gaps", [])
    assert any(r["kind"] == kind for r in base["tests"]["rows"])
    for error, failed in ((RuntimeError, [f"tests:{cause}:RuntimeError"]), (ValidationError, [])):
        secs = await build({op}, error)
        assert rb.brief_verdict(secs) == ("covered_no_gaps", [])
        assert rb.failed_reads(secs) == failed
        assert not any(r["kind"] == kind for r in secs["tests"]["rows"])


@pytest.mark.asyncio
async def test_a_drifted_source_file_or_a_failed_drift_read_marks_the_run_first_row_cut() -> None:
    """The gate maps the diff's lines onto the rows the index holds: a changed source file
    the index holds at another revision, or a drift read that failed, makes its list a cut
    one; a drifted file of no source kind maps no line."""

    async def first(inp: rb.BriefInputs) -> dict[str, Any]:
        payload = await review_brief_build.build_brief(
            inp, call=_Calls(), repo=_Repo(), tracker_rows=_tracker_served, now=_fixed_now
        )
        return payload["sections"]["tests"]["rows"][0]

    assert "cut" not in await first(_inputs())
    src = dataclasses.replace(_inputs(), drifted=("src/Core/Settings.cpp",))
    assert (await first(src))["cut"] is True
    failed = dataclasses.replace(_inputs(), drift_failed="drift:TimeoutError")
    assert (await first(failed))["cut"] is True
    doc = dataclasses.replace(
        _inputs(), changed_paths=[*PATHS, "src/README.md"], drifted=("src/README.md",)
    )
    assert "cut" not in await first(doc)


_OPEN = dataclasses.replace(_inputs(), open=True, head_sha="a" * 40)
_TEST_DIFF = "--- a/tests/unit/test_x.py\n+++ b/tests/unit/test_x.py\n@@ -1 +1 @@\n-a\n+b\n"
_DELETING = "--- a/tests/unit/test_x.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n"
_DELETED_ROW = {"test_path": "tests/unit/test_x.py", "why": "changed_test", "must_run": True}


async def _run_first_of(
    call: Any,
    inp: rb.BriefInputs = _OPEN,
    *,
    paths: list[str] | None = None,
    diff: str = _TEST_DIFF,
    moved: bool = False,
) -> dict[str, Any]:
    """The `run_first` row of a tests section with no claim and no home."""
    sec = await review_brief_build._tests_section(
        call, inp, [], [], [], paths=paths or [], diff=diff, moved=moved
    )
    return dict(sec["rows"][0])


def _answering(*, ahead: tuple[dict[str, Any], ...] = (), **gate: Any) -> Any:
    """`_Calls` whose code.test_gate answer puts the rows `ahead` before its own `tests`
    and then carries the fields `gate`."""
    calls = _Calls()

    async def answer(op: str, body: dict[str, Any]) -> Any:
        out = await calls(op, body)
        if op != "code.test_gate":
            return out
        return {**out, "tests": [*ahead, *out["tests"]], **gate}

    return answer


@pytest.mark.asyncio
async def test_the_tests_to_run_first_alone_leave_the_section_a_lower_bound() -> None:
    """A PR with no claim and no home still names its tests to run first; the row says
    nothing of what a claim read, so the section stays `lower_bound` with no verdict."""
    calls = _Calls()
    out = await review_brief_build._tests_section(
        calls, _OPEN, [], [], [], paths=["tests/unit/test_x.py"], diff=_TEST_DIFF, moved=False
    )
    assert [r["kind"] for r in out["rows"]] == ["run_first"]
    assert out["epistemic"] == "lower_bound" and out["verdict"] == "no_subjects"
    assert "cut" not in out["rows"][0]
    # the gate reads the diff it is handed and all its rows
    body = next(b for op, b in calls.calls if op == "code.test_gate")
    assert body["diff"] == _TEST_DIFF and body["limit"] == 200


@pytest.mark.asyncio
async def test_an_open_prs_diff_reaches_the_gate_as_written() -> None:
    """The index holds an open PR's base, the diff's old side: the gate reads the diff as
    written, where a merged PR's is reversed."""
    calls = _Calls()
    await review_brief_build.build_brief(
        _OPEN, call=calls, repo=_Repo(), tracker_rows=_tracker_served, now=_fixed_now
    )
    assert next(b for op, b in calls.calls if op == "code.test_gate")["diff"] == DIFF


@pytest.mark.asyncio
async def test_the_tests_to_run_first_say_cut_when_the_gate_read_a_cut_change() -> None:
    """A changed file the gate did not read (past its file cap and outside the diff, a file
    the diff deletes there, or past the 200 paths it reads), a diff past its cap, a gate
    that cut its own walk, and a changed source file read on another revision each say the
    list and counts are of a cut read. A gate that held more rows than it returned is no
    cut read, and a file past the cap whose hunks the diff carries is read."""
    calls = _Calls()
    wide = [f"tests/unit/test_{i}.py" for i in range(51)]
    gone = "--- a/src/a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
    many = [f"tests/unit/test_{i}.py" for i in range(201)]
    every = "".join(f"--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-a\n+b\n" for p in many)
    for paths, diff in (
        (wide, _TEST_DIFF),
        (many, every),
        ([*wide[:50], "src/a.py"], _TEST_DIFF + gone),
        ([], _TEST_DIFF + "+" * rb.MAX_DIFF_CHARS),
    ):
        assert (await _run_first_of(calls, paths=paths, diff=diff))["cut"] is True
    assert (await _run_first_of(_answering(causes=["truncated"])))["cut"] is True
    assert (await _run_first_of(calls, moved=True))["cut"] is True
    # a brief built from its changed paths alone cannot tell the files the PR deletes
    unread = dataclasses.replace(_inputs(), diff="", diff_unread=True)
    assert (await _run_first_of(calls, unread, paths=["src/a.py"], diff=""))["cut"] is True
    assert "cut" not in await _run_first_of(_answering(tests_capped=True))
    read = await _run_first_of(calls, paths=[*wide[:50], "tests/unit/test_x.py"])
    assert "cut" not in read


@pytest.mark.asyncio
async def test_a_test_file_the_pr_deletes_is_neither_listed_nor_counted() -> None:
    """Whether git prints the deletion with a `+++ /dev/null` side, with only `deleted file
    mode` (a binary or an empty file), or as a rename away from the path; a gate whose rows
    are all deleted files still counts its other tests."""
    bare = "diff --git a/tests/unit/test_x.py b/tests/unit/test_x.py\ndeleted file mode 100644\n"
    renamed = (
        "diff --git a/tests/unit/test_x.py b/tests/unit/test_y.py\nsimilarity index 100%\n"
        "rename from tests/unit/test_x.py\nrename to tests/unit/test_y.py\n"
    )
    with_deleted = _answering(ahead=(_DELETED_ROW,), tests_total=6, must_run_total=2)
    for deletion in (_DELETING, bare, renamed):
        row = await _run_first_of(with_deleted, dataclasses.replace(_OPEN, diff=deletion))
        assert "tests/unit/test_x.py" not in [t["test_path"] for t in row["tests"]]
        assert (row["must_run_left_out"], row["others_left_out"]) == (0, 9)
    only_deleted = _answering(
        tests=[_DELETED_ROW], tests_total=4, must_run_total=2, tests_unnamed=0
    )
    row = await _run_first_of(only_deleted, dataclasses.replace(_OPEN, diff=_DELETING))
    assert row["tests"] == [] and (row["must_run_left_out"], row["others_left_out"]) == (1, 2)
    assert row["note"] == (
        "1 tied file(s) left out, none listed; 2 other test file(s) left out: code.test_gate"
        " lists or counts them"
    )


@pytest.mark.asyncio
async def test_a_merged_prs_deleted_tests_are_read_off_its_own_diff() -> None:
    """A merged PR's gate reads the reversed diff, where a deletion git printed with no
    `deleted file mode` line reads as a change: the deleted files come from the PR's own
    diff, so its deleted test is neither listed nor counted."""
    merged = dataclasses.replace(_inputs(), diff=_DELETING)
    row = await _run_first_of(
        _answering(ahead=(_DELETED_ROW,), tests_total=6, must_run_total=2),
        merged,
        diff=rb.reversed_diff(_DELETING),
    )
    assert "tests/unit/test_x.py" not in [t["test_path"] for t in row["tests"]]
    assert (row["must_run_left_out"], row["others_left_out"]) == (0, 9)


@pytest.mark.asyncio
async def test_a_gate_that_names_no_test_but_counts_cut_leads_gives_a_row_of_the_count() -> None:
    row = await _run_first_of(
        _answering(tests=[], tests_total=0, must_run_total=0, tests_unnamed=7)
    )
    assert row["tests"] == [] and row["others_left_out"] == 7
    assert row["note"].startswith("no test is tied to the change itself; 7 other test file(s)")


@pytest.mark.asyncio
async def test_a_gate_that_lists_and_counts_no_test_leaves_the_row_out() -> None:
    """Nor does a gate whose only rows are files the PR deletes and that counts no other."""
    empty = _answering(tests=[], tests_total=0, must_run_total=0, tests_unnamed=0)
    only_gone = _answering(tests=[_DELETED_ROW], tests_total=1, must_run_total=1, tests_unnamed=0)
    for call, inp in ((empty, _OPEN), (only_gone, dataclasses.replace(_OPEN, diff=_DELETING))):
        sec = await review_brief_build._tests_section(
            call, inp, [], [], [], paths=[], diff=_TEST_DIFF, moved=False
        )
        assert [r for r in sec["rows"] if r.get("kind") == "run_first"] == []


@pytest.mark.asyncio
async def test_a_token_budget_trims_the_tests_to_run_first_last() -> None:
    """`apply_budget` drops a section's rows from its end, so the first row goes last."""
    calls = _Calls()
    sec = await review_brief_build._tests_section(
        calls, _OPEN, ["DB::f", "DB::g"], [], [], paths=[], diff=_TEST_DIFF, moved=False
    )
    assert sec["rows"][0]["kind"] == "run_first" and len(sec["rows"]) > 1
    first = rb.estimate_tokens(sec["rows"][:1])
    trimmed, _ = rb.apply_budget({"tests": sec}, ["tests"], first)
    assert [r["kind"] for r in trimmed["tests"]["rows"]] == ["run_first"]


@pytest.mark.asyncio
async def test_a_compiler_tier_name_past_a_field_limit_is_refused_not_failed() -> None:
    """The brief's op seam builds each op's input model: a name past `symbol`'s 300
    characters (a compiler-tier name with its anonymous-namespace path and parameter list)
    is refused before the read, on every build."""
    name = "DB::$anonymous_namespace_src/Functions/getMacro.cpp::" + "f(" + "int, " * 60 + ")"
    with pytest.raises(Exception) as raised:
        await h.call_code_op("code.coverage_claim", {"org": ORG, "namespace": NS, "symbol": name})
    assert rb.refused(raised.value)
    assert not rb.refused(TimeoutError()) and not rb.refused(RuntimeError())


@pytest.mark.asyncio
async def test_the_paths_section_stores_its_first_rows_and_counts_every_path() -> None:
    docs = [f"docs/en/page{i:03}.md" for i in range(250)]
    paths = [*docs, "src/Core/Settings.cpp"]
    kinds = await review_brief_build._path_kinds(_inputs(), None, paths, [])
    sec = review_brief_build._paths_section(None, paths, _inputs(), "", kinds)
    assert len(sec["rows"]) == rb.PATHS_ROWS and sec["rows_total"] == 251
    assert sec["verdict"] == "src"  # the source path past the stored rows
    assert sec["note"] == "the first 200 of 251 changed paths"


@pytest.mark.asyncio
async def test_an_open_brief_whose_overlay_was_off_names_why() -> None:
    """Impact's overlay could not read the PR's head: the brief holds the base's functions
    alone, folds nothing, and its verdict names why."""

    class _Off(_Calls):
        async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
            out = await super().__call__(op, body)
            if op == "code.impact":
                out = {**out, "overlay": False, "overlay_note": "no_merge_base"}
            return out

    payload = await review_brief_build.build_brief(
        dataclasses.replace(_inputs(), open=True),
        call=_Off(),
        repo=_Repo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    assert payload["overlay_note"] == "no_merge_base" and "overlay_added" not in payload
    symbols = payload["sections"]["symbols"]
    assert "collapsed" not in symbols
    # (the fixture's claims say `uncovered`, a gap that comes first)
    assert rb.brief_verdict({"symbols": symbols}, overlay_note=payload["overlay_note"]) == (
        "unsettled",
        ["overlay:no_merge_base"],
    )


class _CutCalls(_Calls):
    """Impact as it answers a request cut to its caps: the first fifty files, the first
    `MAX_DIFF_CHARS` of the diff; every coverage claim covered."""

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "code.coverage_claim":
            return {"verdict": "covered_by", "strongest_tier": "exact", "tests": []}
        if op != "code.impact":
            return await super().__call__(op, body)
        assert len(body["files"]) == rb.SEED_FILES
        assert len(body["diff"]) == rb.MAX_DIFF_CHARS
        return {
            "touched_symbols": [],
            "verdict": "no_indexed_paths",
            "epistemic": "exact",
            "causes": [],
            "paths_seen": [{"path": p, "class": "doc"} for p in body["files"]],
        }


@pytest.mark.asyncio
async def test_what_the_impact_read_left_out_of_the_pr_keeps_the_verdict_open() -> None:
    """Sixty documents ahead of a settings file whose hunk lies past the diff impact reads:
    impact sees documents alone, but the paths section classifies every changed path and
    names the cut, so the brief is not `no_source_change` beside the setting it lists."""
    docs = [f"docs/en/page{i:02}.md" for i in range(60)]
    long_line = "x" * 3500
    filler = "".join(
        f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-a\n+{long_line}\n"
        for p in docs
    )
    settings_hunk = DIFF.split("diff --git a/src/Core/SettingsChangesHistory.cpp")[0]
    inp = dataclasses.replace(
        _inputs(), diff=filler + settings_hunk, changed_paths=[*docs, "src/Core/Settings.cpp"]
    )
    payload = await review_brief_build.build_brief(
        inp, call=_CutCalls(), repo=_Repo(), tracker_rows=_tracker_not_bound, now=_fixed_now
    )
    secs = payload["sections"]
    assert secs["paths"]["verdict"] == "src" and len(secs["paths"]["rows"]) == 61
    assert secs["paths"]["causes"] == ["diff_cut", "not_read:1"]
    assert {r["name"] for r in secs["settings"]["rows"]} == {"old_flag", "new_flag"}
    assert rb.brief_verdict(secs) == ("unsettled", ["paths:diff_cut", "paths:not_read:1"])


class _ClassedCalls(_Calls):
    """Impact as it answers a PR whose paths it reads by their prefix: `src` or `test`."""

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op != "code.impact":
            return await super().__call__(op, body)
        assert len(body["diff"]) == rb.MAX_DIFF_CHARS
        return {
            "touched_symbols": [],
            "verdict": "no_indexed_paths",
            "epistemic": "exact",
            "causes": [],
            "paths_seen": [
                {"path": p, "class": "src" if p.startswith("src/") else "test"}
                for p in body["files"]
            ],
        }


@pytest.mark.asyncio
async def test_a_cut_that_leaves_no_source_hunk_unread_names_no_cut() -> None:
    """A test and its expected output, which runs past the diff impact reads: every path is
    a test, so the cut leaves nothing the verdict reads, and the brief is
    `no_source_change`. A source change ahead of that output is read whole, and the cut
    is named only once the source change lies past it."""
    test = "tests/queries/0_stateless/03999_rows.sql"
    ref = test.removesuffix(".sql") + ".reference"
    rows = "".join(f"+row {i:08}\n" for i in range(30_000))

    def added(path: str, body: str) -> str:
        n = body.count("\n")
        return (
            f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{n} @@\n{body}"
        )

    source = DIFF.split("diff --git a/src/Core/SettingsChangesHistory.cpp")[0]
    tests = added(test, "+SELECT number FROM numbers(30000);\n") + added(ref, rows)
    briefs = []
    for diff, paths, verdict, causes in (
        (tests, [test, ref], "test_only", []),
        (source + tests, [*PATHS[:1], test, ref], "src", []),
        (tests + source, [test, ref, *PATHS[:1]], "src", ["diff_cut"]),
    ):
        inp = dataclasses.replace(_inputs(), diff=diff, changed_paths=paths)
        payload = await review_brief_build.build_brief(
            inp, call=_ClassedCalls(), repo=_Repo(), tracker_rows=_tracker_not_bound, now=_fixed_now
        )
        secs = payload["sections"]
        assert (secs["paths"]["verdict"], secs["paths"]["causes"]) == (verdict, causes)
        briefs.append(secs)
    assert rb.brief_verdict(briefs[0]) == ("no_source_change", [])


_MACRO, _SETTING = "src/Functions/getMacro.cpp", "src/Functions/getSetting.cpp"
_STORAGE, _SCIP_ONLY = "src/Storages/StorageFoo.cpp", "src/Functions/getSettingOrDefault.cpp"
_FACTORY = "src/Functions/FunctionFactory.cpp"
_ANON = "DB::$anonymous_namespace_src/Functions/getMacro.cpp::"


def _new_file(path: str, lines: int) -> str:
    body = "\n".join(f"+line {i}" for i in range(1, lines + 1))
    return f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{lines} @@\n{body}\n"


# The PR adds four files and changes two lines of the factory: its one-line override at
# line 20 and `registerFunction` at line 200
_WIRING_DIFF = (
    _new_file(_MACRO, 100)
    + _new_file(_SETTING, 80)
    + _new_file(_STORAGE, 80)
    + _new_file(_SCIP_ONLY, 30)
    + f"diff --git a/{_FACTORY} b/{_FACTORY}\n--- a/{_FACTORY}\n+++ b/{_FACTORY}\n"
    + "@@ -20 +20 @@\n-    bool isDeterministic() const override { return true; }\n"
    + "+    bool isDeterministic() const override { return false; }\n"
    + "@@ -200 +200 @@\n-    old();\n+    new();\n"
)


def _fn(
    sid: str,
    path: str,
    qn: str,
    start: int,
    end: int,
    tier: str = "treesitter",
    kind: str = "function",
    tier_ids: list[str] | None = None,
    signature: str = "()",
) -> dict[str, Any]:
    """One definition as `functions_for_paths` serves it: where both tiers hold it, the
    compiler row with the parser's extent and `tier_ids`, one id when both tiers name it
    by one."""
    return {
        "symbol_id": sid,
        "path": path,
        "qualified_name": qn,
        "start_line": start,
        "end_line": end,
        "tier": tier,
        "kind": kind,
        "signature": signature,
        **({"tier_ids": tier_ids} if tier_ids else {}),
    }


class _WiringRepo:
    """A PR that adds SQL functions and a storage: the registrations, factory, constructor
    and one-line override it adds beside the functions that carry its logic, and the
    factory's members it changes."""

    # The functions of each file at the merged PR's parent and at an open PR's head, as
    # code.impact places the lines a diff adds (`symbol.diff.NewSide`)
    parent_side: ClassVar[dict[str, list[tuple[int, int, str]]]] = {}
    head_side: ClassVar[dict[str, list[tuple[int, int, str]]]] = {}
    # call sites per edge target id; the parser's ids (`-ts`) carry the sites only the
    # parser saw
    SITES: ClassVar[dict[str, tuple[int, int]]] = {
        "s-ctor-ts": (1, 0),  # `std::make_shared<FunctionGetMacro>` in its own `create`
        "s-const-ts": (1, 0),  # an adaptor in a file the compiler tier does not build
        "s-exec": (1, 1),
        "s-create2": (2, 1),
        "s-alias": (40, 40),
        "s-regfn": (300, 300),
    }

    def __init__(self, *, counts_fail: bool = False, edges_fail: bool = False) -> None:
        self.counts_fail, self.edges_fail = counts_fail, edges_fail
        self.asked: list[list[str]] = []

    async def file_rows_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, dict[str, Any]]:
        return await _file_rows(paths)

    async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        macro = "DB::FunctionGetMacro"
        return [
            _fn("c-macro", _MACRO, macro, 10, 85, "scip", "class"),
            _fn("c-setting", _SETTING, "DB::FunctionGetSetting", 8, 50, "scip", "class"),
            _fn("c-factory", _FACTORY, "DB::FunctionFactory", 1, 300, "scip", "class"),
            _fn("s-reg1", _MACRO, "DB::REGISTER_FUNCTION", 90, 95),
            _fn("s-reg2", _SETTING, "DB::REGISTER_FUNCTION", 70, 75),
            # both tiers under one id: the compiler row with the parser's extent
            _fn("s-create1", _MACRO, f"{macro}::create", 20, 23, "scip"),
            _fn(
                "s-ctor",
                _MACRO,
                f"{macro}::FunctionGetMacro",
                25,
                28,
                "scip",
                "function",
                ["s-ctor", "s-ctor-ts"],
            ),
            # overloads: the parser's names carry no parameter list
            _fn("s-name1", _MACRO, f"{macro}::getName", 30, 30),
            _fn("s-name2", _MACRO, f"{macro}::getName", 31, 35),
            _fn(
                "s-det",
                _MACRO,
                _ANON + "FunctionGetMacro::isDeterministic",
                40,
                40,
                "scip",
                "function",
                ["s-det", "s-det-ts"],
            ),
            _fn(
                "s-const",
                _MACRO,
                f"{macro}::useDefaultImplementationForConstants",
                41,
                41,
                "scip",
                "function",
                ["s-const", "s-const-ts"],
            ),
            _fn("s-exec", _MACRO, f"{macro}::executeImpl", 50, 80, "scip"),
            # a function a macro expands to: only the compiler tier holds it, one line
            _fn("s-macro", _MACRO, f"{macro}::getReturnTypeImpl", 45, 45, "scip"),
            _fn("s-free", _SETTING, "DB::create", 1, 3),
            # a `create` that parses its arguments
            _fn("s-create2", _SETTING, "DB::FunctionGetSetting::create", 10, 40, "scip"),
            # a registry method: every registration calls it
            _fn("s-alias", _SETTING, "DB::IFactoryWithAliases::registerAlias", 60, 62),
            _fn("s-regfn", _FACTORY, "DB::FunctionFactory::registerFunction", 195, 205),
            _fn("s-fdet", _FACTORY, "DB::FunctionFactory::isDeterministic", 20, 20),
            # a registration whose creator lambda checks the engine's arguments
            _fn("s-storage", _STORAGE, "DB::registerStorageFoo", 10, 69),
            # a file only the compiler tier holds: its one-line spans are no extents
            _fn(
                "s-orig",
                _SCIP_ONLY,
                "DB::FunctionGetSettingOrDefault::isDeterministic",
                12,
                12,
                "scip",
            ),
        ]

    async def caller_counts(self, org: str, ns: str, definitions: dict[str, str]) -> Any:
        if self.counts_fail:
            raise RuntimeError("edges down")
        # every tier id, by its definition
        assert definitions.get("s-ctor-ts", "s-ctor") == "s-ctor"
        out: dict[str, dict[str, int]] = {}
        for tid, d in definitions.items():
            n, reg = self.SITES.get(tid, (0, 0))
            c = out.setdefault(d, {"call_sites": 0, "registration": 0})
            c["call_sites"] += n
            c["registration"] += reg
        return out

    async def symbol_stats(self, *a: Any, **kw: Any) -> dict[str, dict[str, Any]]:
        return {}

    async def edges_for_symbols(
        self, org: str, ns: str, ids: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        assert kw["direction"] == "callers" and kw["edge_kinds"] == ["calls"]
        self.asked.append(sorted(ids))
        if self.edges_fail:
            raise RuntimeError("edges down")
        return [
            {"to_symbol_id": "s-ctor-ts", "from_qualified_name": "DB::FunctionGetMacro::create"},
        ]

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return SHA

    async def pr_merge_facts(self, *a: Any, **kw: Any) -> None:
        return None  # the merge ledger has no row of the PR

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        return None


_NEW_FILES = (_MACRO, _SETTING, _STORAGE, _SCIP_ONLY)


class _WiringCalls(_Calls):
    """Impact as it answers a diff: its touched functions and `unmapped_changes` from the
    mapping code.impact runs (`symbol.diff`) over `repo`'s rows, every file read, the
    lines the diff adds placed on `new_side` (each file's functions, `(start_line,
    end_line, qualified_name)`), by default the repo's parent for a merged PR's diff and
    its head for an open PR's. `covered` claims every subject covered; `overlay` answers
    as for an open PR, whose overlay seeds the functions of the files it adds, or the
    functions `added` at its head."""

    def __init__(
        self,
        *,
        covered: bool = False,
        overlay: bool = False,
        repo: Any = None,
        added: list[dict[str, Any]] | None = None,
        new_side: dict[str, list[tuple[int, int, str]]] | None = None,
    ) -> None:
        super().__init__()
        self.covered, self.overlay, self.added = covered, overlay or bool(added), added
        self.repo = repo or _WiringRepo()
        self.new_side = new_side

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        from server.code.app.symbol.diff import _parse_unified_diff_full, touched_by_diff
        from server.code.app.symbol.impact import _touched_wire
        from server.code.domain.index.verdicts import paths_seen

        if op == "code.coverage_claim" and self.covered:
            self.calls.append((op, body))
            return {"verdict": "covered_by", "strongest_tier": "exact", "tests": []}
        if op != "code.impact":
            return await super().__call__(op, body)
        self.calls.append((op, body))
        _, _, changes = _parse_unified_diff_full(body["diff"])
        # the rows of the paths it was asked about, as impact reads them
        seeds = {*body["files"], *changes}
        fns = [f for f in await self.repo.functions_for_paths() if f["path"] in seeds]
        side = self.new_side
        if side is None:
            side = self.repo.parent_side if "new_side_sha" in body else self.repo.head_side
        side = self._paired(side, fns)
        new = [f for f in fns if f["path"] in _NEW_FILES and f["kind"] != "class"]
        added = (
            [{**f, "tier": "overlay", "via": "added"} for f in self.added or new]
            if self.overlay
            else []
        )
        # as impact: a prototype may be placed on a function the PR adds, which is listed
        # once
        touched, _, unmapped = touched_by_diff(fns, changes, new_side=side, added=added)
        held = {(t["path"], t["symbol_id"]) for t in touched}
        rows, _ = _touched_wire(
            [*touched, *(f for f in added if (f["path"], f["symbol_id"]) not in held)],
            ids=body.get("touched_ids", False),
        )
        return {
            "touched_symbols": rows,
            "by_hop_counts": {1: 7},
            "verdict": "" if rows else "no_seeds_in_hunks",
            "epistemic": "lower_bound",
            "causes": ["unmapped_changes"] if unmapped else [],
            "paths_seen": paths_seen(body["files"], limit=len(body["files"])),
            **({"overlay": True} if self.overlay else {}),
        }

    def _paired(
        self, side: dict[str, list[tuple[int, int, str]]], fns: list[dict[str, Any]]
    ) -> dict[str, list[tuple[int, int, str]]]:
        """`side` paired as code.impact pairs a new side (`paired_extents`): on the parser
        tier's row of each function row, under the parser's name and id (the last of its
        `tier_ids`), and a function `added` at the head on itself."""
        from server.code.app.symbol.diff import paired_extents

        own = {str(f["qualified_name"]): str(f["symbol_id"]) for f in self.added or []}
        parser = [
            {
                **f,
                "symbol_id": (f.get("tier_ids") or [f["symbol_id"]])[-1],
                "qualified_name": str(f["qualified_name"]).replace(_ANON, "DB::"),
            }
            for f in fns
            if f["kind"] != "class"
        ]
        return {
            p: paired_extents(
                [(a, b, q, own.get(q, "")) for a, b, q in extents],
                [r for r in parser if r["path"] == p],
                [f for f in fns if f["path"] == p],
            )
            for p, extents in side.items()
        }


def _wiring_inputs() -> rb.BriefInputs:
    paths = [*_NEW_FILES, _FACTORY]
    return dataclasses.replace(_inputs(), diff=_WIRING_DIFF, changed_paths=paths)


def test_impact_maps_a_merged_prs_added_files_only_on_its_reversed_diff() -> None:
    """code.impact reads a diff on its old side. A merged PR's diff as written has no old
    line in a file it adds; reversed, its old side is the merge commit the index holds, and
    the added files' functions are touched."""
    from server.code.app.symbol.diff import _parse_unified_diff_full, _touched_rows_for_diff

    fns = asyncio.run(_WiringRepo().functions_for_paths())
    _, _, changes = _parse_unified_diff_full(_WIRING_DIFF)
    touched, _, unmapped = _touched_rows_for_diff(fns, changes)
    factory = {"DB::FunctionFactory::isDeterministic", "DB::FunctionFactory::registerFunction"}
    assert {t["qualified_name"] for t in touched} == factory and unmapped == 4
    _, _, changes = _parse_unified_diff_full(rb.reversed_diff(_WIRING_DIFF))
    touched, _, _ = _touched_rows_for_diff(fns, changes)
    names = {t["qualified_name"] for t in touched}
    assert factory < names and {"DB::registerStorageFoo", "DB::create"} < names


@pytest.mark.asyncio
async def test_a_registration_reads_the_history_of_its_own_file() -> None:
    """`DB::REGISTER_FUNCTION` is every registration's name: read alone it resolves to
    another file's definition, whose revert would mark the PR's registration as a
    regression. The record is read as `path:name`, and one of another file's definition is
    `unknown`."""
    asked: list[str] = []
    own = {"Layout": "src/(group)/layout.tsx"}  # a bare name that resolves to its own file

    async def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
        asked.append(body["name"])
        path = body["name"].split(":", 1)[0] if "/" in body["name"] else ""  # `path:name`
        path = path or own.get(body["name"], "")
        return {
            "verdict": "history",
            "symbol": {"path": path or "src/other/elsewhere.cpp"},  # a bare name: elsewhere
            "summary": {"prs_total": 3, "fix_prs": 1, "reverts": int(not path)},
        }

    defs = [("DB::REGISTER_FUNCTION", "src/Functions/getMacro.cpp")]
    hist = await review_brief_build._history_section(call, _inputs(), defs)
    assert asked == ["src/Functions/getMacro.cpp:DB::REGISTER_FUNCTION"]
    assert hist["verdict"] == "file_fixes"
    assert hist["rows"][0]["path"] == "src/Functions/getMacro.cpp"

    # A path or name the form cannot carry reads the bare name. A record of another file's
    # definition neither marks the PR nor settles it; one of its own file's counts. Route
    # directories (`[id]`, `(group)`) are paths the form carries.
    asked.clear()
    defs = [
        ("main", "utils/check-style/check"),
        ("Page", "src/app/[id]/page.tsx"),
        ("Layout", "src/(group)/layout.tsx"),
        ("(anonymous namespace)::f", "src/a.cpp"),
    ]
    hist = await review_brief_build._history_section(call, _inputs(), defs)
    assert asked == [
        "main",
        "src/app/[id]/page.tsx:Page",
        "src/(group)/layout.tsx:Layout",
        "(anonymous namespace)::f",
    ]
    verdicts = {r["qualified_name"]: r["verdict"] for r in hist["rows"]}
    assert verdicts == {
        "main": "unknown",
        "Page": "history",
        "Layout": "history",
        "(anonymous namespace)::f": "unknown",
    }
    assert {r["reverts"] for r in hist["rows"]} == {0}
    assert (hist["verdict"], hist["causes"]) == ("file_fixes", ["unknown:2"])

    # a form past the op's name bound reads the bare name, which the op still takes
    bound = CodeSymbolHistoryInput.model_fields["name"].metadata[0].max_length
    assert review_brief_build.HISTORY_NAME_MAX == bound
    fits = "DB::" + "x" * (bound - len("src/a.cpp:DB::"))
    assert review_brief_build._history_name(fits, "src/a.cpp") == f"src/a.cpp:{fits}"
    assert review_brief_build._history_name(fits + "x", "src/a.cpp") == fits + "x"


@pytest.mark.asyncio
async def test_the_symbols_section_collapses_the_wiring_the_pr_adds_and_nothing_else_reaches() -> (
    None
):
    repo, calls = _WiringRepo(), _WiringCalls(covered=True)
    payload = await review_brief_build.build_brief(
        _wiring_inputs(), call=calls, repo=repo, tracker_rows=_tracker_not_bound, now=_fixed_now
    )
    secs = payload["sections"]
    sym = secs["symbols"]
    # Impact, sent the diff read from the merge commit, touches the functions of the four
    # files the PR adds and the factory's two changed members; the brief keeps: a
    # registry method every registration calls, a `create` of 31 lines, a
    # one-line override a caller only the parser saw calls, the factory's members the PR
    # changes (a one-line override among them), two overloads that share a count, a
    # function only the compiler tier holds (in a file the parser reads, and in one it
    # does not), a free `create`, a registration of 60 lines, and a function only a
    # registration calls; in `round_robin_by_file` order, each file's rows that may fold
    # (short wiring the PR adds) after its other rows, and a function only the compiler
    # tier holds, whose extent is unknown, among the rows that cannot fold
    kept = [
        "DB::FunctionFactory::registerFunction",
        "DB::FunctionGetSetting::create",
        "DB::FunctionGetMacro::executeImpl",
        "DB::FunctionGetSettingOrDefault::isDeterministic",
        "DB::registerStorageFoo",
        "DB::FunctionFactory::isDeterministic",
        "DB::IFactoryWithAliases::registerAlias",
        "DB::FunctionGetMacro::getName",
        "DB::FunctionGetMacro::getReturnTypeImpl",
        "DB::create",
        "DB::FunctionGetMacro::useDefaultImplementationForConstants",
        "DB::FunctionGetMacro::getName",
    ]
    assert [r["qualified_name"] for r in sym["rows"]] == kept
    assert not any("via" in r for r in sym["rows"])
    assert sym["collapsed"] == {"registration": 2, "factory": 1, "constructor": 1, "one_line": 1}
    assert sym["note"].startswith("12 touched definitions and 5 collapsed;")
    # the callers are read once, in both tiers, for the factories and constructors with
    # outside sites: the constructor's one site is in the parser's edges
    assert repo.asked == [["s-ctor", "s-ctor-ts"]]
    # the fan-out runs over the first six names of the picked rows, in the same order, and
    # names the rest: the macro file's claim is its `executeImpl`, not the wiring it adds
    first = [
        "DB::FunctionFactory::registerFunction",
        "DB::FunctionGetSetting::create",
        "DB::FunctionGetMacro::executeImpl",
        "DB::FunctionGetSettingOrDefault::isDeterministic",
        "DB::registerStorageFoo",
        "DB::FunctionFactory::isDeterministic",
    ]
    claimed = [b.get("symbol") for op, b in calls.calls if op == "code.coverage_claim"]
    assert claimed == first
    # each read names the touched row's own file
    history = [b["name"] for op, b in calls.calls if op == "code.symbol_history"]
    files = [_FACTORY, _SETTING, _MACRO, _SCIP_ONLY, _STORAGE, _FACTORY]
    assert history == [f"{p}:{n}" for p, n in zip(files, first, strict=True)]
    # a record is read per definition: the two files' registrations are two
    assert (secs["tests"]["causes"], secs["history"]["causes"]) == (
        ["not_claimed:9"],
        ["not_read:10"],
    )
    # the files the PR adds hold lines outside every function (the fixture's lines 1-9
    # of `getMacro.cpp`, its includes and namespace lines): those changes were checked by
    # nothing
    assert sym["causes"] == ["unmapped_changes"]
    assert rb.brief_verdict(secs) == ("unsettled", ["symbols:unmapped_changes"])

    # callers read failed: a constructor whose one site is unread stays
    with degradations.unit():
        payload = await review_brief_build.build_brief(
            _wiring_inputs(),
            call=_WiringCalls(),
            repo=_WiringRepo(edges_fail=True),
            tracker_rows=_tracker_not_bound,
            now=_fixed_now,
        )
        assert "code_index: wiring_callers_unread (RuntimeError)" in degradations.current()
    assert payload["sections"]["symbols"]["collapsed"] == {
        "registration": 2,
        "factory": 1,
        "one_line": 1,
    }
    # and the read is named, so the brief is not stored; no verdict rests on it
    assert payload["sections"]["symbols"]["failed"] == ["edges_for_symbols:RuntimeError"]
    assert "edges_for_symbols:RuntimeError" not in payload["sections"]["symbols"]["causes"]
    # call sites uncounted, or an open PR (its diff is its head's, which the index rows
    # are not at; its added functions are the overlay's): nothing folds
    for inp, repo, calls in (
        (_wiring_inputs(), _WiringRepo(counts_fail=True), _WiringCalls()),
        (
            dataclasses.replace(_wiring_inputs(), open=True),
            _WiringRepo(),
            _WiringCalls(overlay=True),
        ),
    ):
        payload = await review_brief_build.build_brief(
            inp, call=calls, repo=repo, tracker_rows=_tracker_not_bound, now=_fixed_now
        )
        sym = payload["sections"]["symbols"]
        assert "collapsed" not in sym and len(sym["rows"]) == 17


# A registration the PR adds to `getSetting.cpp` after line 68, behind a blank line
_ADDED_REGISTRATION = (
    f"diff --git a/{_SETTING} b/{_SETTING}\n--- a/{_SETTING}\n+++ b/{_SETTING}\n"
    "@@ -68,0 +69,7 @@\n+\n+REGISTER_FUNCTION(GetSetting)\n+{\n"
    "+    factory.registerFunction<FunctionGetSetting>();\n"
    '+    factory.registerAlias("getSettingAlias", "getSetting");\n+    // aliases\n+}\n'
)


@pytest.mark.asyncio
async def test_a_pr_that_adds_only_wiring_is_claimed_for_it() -> None:
    """Impact, sent the diff read from the merge commit, touches the registration the PR
    inserts, and the blank line above it is no change; the brief folds the registration.
    The fold is how the row shows: the registration is claimed, and its claim decides the
    verdict. A member the PR adds is a change in no function."""
    inp = dataclasses.replace(_inputs(), diff=_ADDED_REGISTRATION, changed_paths=[_SETTING])
    calls = _WiringCalls(covered=True)
    payload = await review_brief_build.build_brief(
        inp,
        call=calls,
        repo=_WiringRepo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    impact = await _WiringCalls()(
        "code.impact",
        {"org": ORG, "namespace": NS, "diff": rb.reversed_diff(inp.diff), "files": [_SETTING]},
    )
    assert impact["causes"] == []
    assert [t["qualified_name"] for t in impact["touched_symbols"]] == ["DB::REGISTER_FUNCTION"]
    secs = payload["sections"]
    sym = secs["symbols"]
    assert (sym["verdict"], sym["rows"], sym["causes"]) == ("touched", [], [])
    assert sym["collapsed"] == {"registration": 1}
    claimed = [b.get("symbol") for op, b in calls.calls if op == "code.coverage_claim"]
    assert claimed == ["DB::REGISTER_FUNCTION"]
    with_rationale = {**secs, "rationale": {"verdict": "none"}}
    assert rb.brief_verdict(with_rationale) == ("covered_no_gaps", [])
    payload = await review_brief_build.build_brief(
        inp,
        call=_WiringCalls(),
        repo=_WiringRepo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    with_rationale = {**payload["sections"], "rationale": {"verdict": "none"}}
    assert rb.brief_verdict(with_rationale) == ("gaps", ["uncovered_symbol"])

    # and a member the PR adds at the end of the file, in no function
    tail = "@@ -79,0 +87 @@\n+static int counter = 0;\n"
    inp = dataclasses.replace(inp, diff=_ADDED_REGISTRATION + tail)
    payload = await review_brief_build.build_brief(
        inp,
        call=_WiringCalls(covered=True),
        repo=_WiringRepo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    secs = {**payload["sections"], "rationale": {"verdict": "none"}}
    assert secs["symbols"]["collapsed"] == {"registration": 1}
    assert rb.brief_verdict(secs) == ("unsettled", ["symbols:unmapped_changes"])


_SHIFT, _SHIFT_TEST = "src/Functions/shift.cpp", "tests/integration/test_shift/test.py"
# The PR adds ten blank lines at the top of the file and changes `k`'s return, ten
# lines lower at the merge commit than at its base
_SHIFT_DIFF = (
    f"diff --git a/{_SHIFT} b/{_SHIFT}\n--- a/{_SHIFT}\n+++ b/{_SHIFT}\n@@ -0,0 +1,10 @@\n"
    + "+\n" * 10
    + "@@ -13 +23 @@\n-        return 1;\n+        return 2 + step;\n"
)
# and a `step` member the PR adds to the class, in no function
_STEP = "@@ -17,0 +28 @@\n+    int step;\n"


_CONF, _RUN = "src/pkg/conf.py", "src/scripts/run.sh"
_TS, _GO = "src/ui/app.ts", "src/cgo/run.go"


class _ShiftRepo(_WiringRepo):
    """`DB::Shift` at the merge commit: `g` at 12-16 and `k` at 21-24, its `step` member at
    line 28; a test of three lines; a Python module and a shell script whose one function
    each is at 5-9. At the parent `g` and `k` are ten lines higher; an open PR's head is
    the merge commit."""

    parent_side: ClassVar[dict[str, list[tuple[int, int, str]]]] = {
        _SHIFT: [(2, 6, "DB::Shift::g"), (11, 14, "DB::Shift::k")],
        _CONF: [(5, 9, "pkg.conf.main")],
        _RUN: [(5, 9, "main")],
    }
    head_side: ClassVar[dict[str, list[tuple[int, int, str]]]] = {
        _SHIFT: [(12, 16, "DB::Shift::g"), (21, 24, "DB::Shift::k")],
        _CONF: [(5, 9, "pkg.conf.main")],
        _RUN: [(5, 9, "main")],
    }

    async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return [
            _fn("c-shift", _SHIFT, "DB::Shift", 11, 30, "scip", "class"),
            _fn("s-g", _SHIFT, "DB::Shift::g", 12, 16),
            _fn("s-k", _SHIFT, "DB::Shift::k", 21, 24, signature="(int step)"),
            _fn("s-t", _SHIFT_TEST, "test_shift.test::test_k", 1, 3),
            _fn("p-main", _CONF, "pkg.conf.main", 5, 9),
            _fn("r-main", _RUN, "main", 5, 9),
        ]


async def _shift_symbols(diff: str, repo: _ShiftRepo) -> dict[str, Any]:
    inp = dataclasses.replace(_inputs(), diff=diff, changed_paths=rb.parse_diff(diff).paths)
    payload = await review_brief_build.build_brief(
        inp,
        call=_WiringCalls(repo=repo),
        repo=repo,
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    return payload["sections"]["symbols"]


@pytest.mark.asyncio
async def test_a_merged_brief_maps_a_hunk_below_a_line_shift_to_its_own_function() -> None:
    """The diff's old line 13 is in `g` at the merge commit the index holds; the change is
    in `k`, at line 23 there. The brief lists `k` and not its neighbour, nor the test the
    PR adds, and the blank lines it adds above both are no change in a function."""
    from server.code.app.symbol.diff import _parse_unified_diff_full, _touched_rows_for_diff

    repo, diff = _ShiftRepo(), _SHIFT_DIFF + _new_file(_SHIFT_TEST, 3)
    # the rows of the files the diff holds, as impact reads them
    fns = [f for f in await repo.functions_for_paths() if f["path"] in (_SHIFT, _SHIFT_TEST)]
    _, _, changes = _parse_unified_diff_full(diff)
    touched, _, _ = _touched_rows_for_diff(fns, changes)
    assert [t["qualified_name"] for t in touched] == ["DB::Shift::g"]
    _, _, changes = _parse_unified_diff_full(rb.reversed_diff(diff))
    touched, _, _ = _touched_rows_for_diff(fns, changes)
    assert {t["qualified_name"] for t in touched} == {"DB::Shift::k", "test_shift.test::test_k"}
    sym = await _shift_symbols(diff, repo)
    assert [r["qualified_name"] for r in sym["rows"]] == ["DB::Shift::k"]
    assert sym["causes"] == []


_GET_FOO = "src/Functions/getFoo.cpp"
_GET_FOO_TEXT = """#include <Functions/IFunction.h>

namespace DB
{
class FunctionGetFoo : public IFunction
{
public:
    static constexpr auto name = "getFoo";
    static FunctionPtr create(ContextPtr) { return std::make_shared<FunctionGetFoo>(); }
    String getName() const override { return name; }
    ColumnPtr executeImpl(const ColumnsWithTypeAndName & args, size_t rows) const override
    {
        auto col = args[0].column->cloneEmpty();
        for (size_t i = 0; i < rows; ++i)
            col->insertDefault();
        return col;
    }
};

REGISTER_FUNCTION(GetFoo)
{
    factory.registerFunction<FunctionGetFoo>();
}
}  // namespace DB
"""


class _GetFooRepo(_WiringRepo):
    """The index at the merge commit of a PR that adds `getFoo.cpp`: its rows."""

    async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return [
            _fn("c-foo", _GET_FOO, "DB::FunctionGetFoo", 5, 18, "scip", "class"),
            _fn("s-foo-create", _GET_FOO, "DB::FunctionGetFoo::create", 9, 9),
            _fn("s-foo-name", _GET_FOO, "DB::FunctionGetFoo::getName", 10, 10),
            _fn("s-foo-exec", _GET_FOO, "DB::FunctionGetFoo::executeImpl", 11, 17),
            _fn("s-foo-reg", _GET_FOO, "DB::REGISTER_FUNCTION", 20, 23),
        ]


@pytest.mark.asyncio
async def test_a_pr_that_adds_a_whole_file_holds_every_line_outside_a_function() -> None:
    """Of the file's lines outside a function only the blank ones have no behaviour of
    their own: its include, namespace lines, braces, access specifier and class head keep
    `unmapped_changes`, though the wiring folds. The `name` constant whose value
    `getName` returns is a member line: it touches the class."""
    from server.code.app.symbol.diff import _parse_unified_diff_full, place_lines

    lines = _GET_FOO_TEXT.splitlines()
    diff = (
        f"diff --git a/{_GET_FOO} b/{_GET_FOO}\n--- /dev/null\n+++ b/{_GET_FOO}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{ln}\n" for ln in lines)
    )
    _, _, changes = _parse_unified_diff_full(rb.reversed_diff(diff))
    missed = place_lines(await _GetFooRepo().functions_for_paths(), changes).unmapped[_GET_FOO]
    outside = [lines[n - 1] for a, b, _ in missed for n in range(a, b + 1)]
    assert "public:" in outside and "#include <Functions/IFunction.h>" in outside
    repo = _GetFooRepo()
    inp = dataclasses.replace(_inputs(), diff=diff, changed_paths=[_GET_FOO])
    payload = await review_brief_build.build_brief(
        inp,
        call=_WiringCalls(covered=True, repo=repo),
        repo=repo,
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    secs = payload["sections"]
    sym = secs["symbols"]
    assert [r["qualified_name"] for r in sym["rows"]] == [
        "DB::FunctionGetFoo",
        "DB::FunctionGetFoo::executeImpl",
    ]
    assert sym["collapsed"] == {"registration": 1, "factory": 1, "one_line": 1}
    with_rationale = {**secs, "rationale": {"verdict": "none"}}
    assert rb.brief_verdict(with_rationale) == ("unsettled", ["symbols:unmapped_changes"])


@pytest.mark.asyncio
async def test_an_open_brief_maps_the_lines_of_a_function_its_overlay_adds() -> None:
    """An open PR inserts a function into `Shift`: at its head that function holds the
    lines it adds, the blank above it has no behaviour, and the covered new function
    settles the brief. A head whose functions lack it leaves its head, braces and body
    in no function: a function head is no member line of the class."""
    body = "+\n+    int h() const\n+    {\n+        return 3;\n+    }\n"
    diff = _file_diff(_SHIFT, f"@@ -18,0 +19,5 @@\n{body}")
    inp = dataclasses.replace(_inputs(), diff=diff, changed_paths=[_SHIFT], open=True)
    h = _fn("o-h", _SHIFT, "DB::Shift::h", 20, 23, "overlay")
    head = [(12, 16, "DB::Shift::g"), (26, 29, "DB::Shift::k")]
    for side, rows, verdict in (
        ([*head, (20, 23, "DB::Shift::h")], ["DB::Shift::h"], ("covered_no_gaps", [])),
        (head, ["DB::Shift::h"], ("unsettled", ["symbols:unmapped_changes"])),
    ):
        calls = _WiringCalls(covered=True, repo=_ShiftRepo(), added=[h], new_side={_SHIFT: side})
        payload = await review_brief_build.build_brief(
            inp, call=calls, repo=_ShiftRepo(), tracker_rows=_tracker_not_bound, now=_fixed_now
        )
        secs = {**payload["sections"], "rationale": {"verdict": "none"}}
        assert [r["qualified_name"] for r in secs["symbols"]["rows"]] == rows
        assert rb.brief_verdict(secs) == verdict


@pytest.mark.parametrize("open_pr", [False, True])
@pytest.mark.asyncio
async def test_a_pr_whose_source_changes_are_blank_or_comment_lines_has_nothing_to_check(
    open_pr: bool,
) -> None:
    """Blank lines and line comments above the class, in no function, merged or open:
    no function is touched, no cause is left, and there is nothing to check."""
    diff = _file_diff(_SHIFT, "@@ -0,0 +1,4 @@\n+\n+    \n+/// Shifts.\n+// By one step.\n")
    inp = dataclasses.replace(_inputs(), diff=diff, changed_paths=[_SHIFT], open=open_pr)
    payload = await review_brief_build.build_brief(
        inp,
        call=_WiringCalls(repo=_ShiftRepo()),
        repo=_ShiftRepo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    secs = {**payload["sections"], "rationale": {"verdict": "none"}}
    assert (secs["symbols"]["verdict"], secs["symbols"]["causes"]) == ("no_seeds_in_hunks", [])
    assert rb.brief_verdict(secs) == ("nothing_to_check", [])


def _file_diff(path: str, hunks: str) -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{hunks}"


@pytest.mark.asyncio
async def test_a_member_the_pr_adds_where_the_hunk_shows_no_line_above_is_a_change() -> None:
    """`step` is in the class body, in no function, and the hunk shows no line above it:
    a macro the hunk does not show may continue onto it, so it stays `unmapped_changes`
    beside the listed `k`, and the class is no subject."""
    sym = await _shift_symbols(_SHIFT_DIFF + _STEP, _ShiftRepo())
    assert ([r["qualified_name"] for r in sym["rows"]], sym["causes"]) == (
        ["DB::Shift::k"],
        ["unmapped_changes"],
    )


class _ClassUncovered(_WiringCalls):
    """`_WiringCalls` whose claims all say `covered_by` but the class `DB::Shift`'s."""

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "code.coverage_claim" and body.get("symbol") == "DB::Shift":
            self.calls.append((op, body))
            return {"verdict": "uncovered", "strongest_tier": "", "tests": []}
        return await super().__call__(op, body)


@pytest.mark.parametrize(
    ("line", "rows"),
    [
        # a member, a changed default, static constants: the class
        ("    int step = 0;", ["DB::Shift"]),
        ("    static constexpr int limit = 8;", ["DB::Shift"]),
        ('    static constexpr auto name = "shift";', ["DB::Shift"]),
        # a prototype of `k`, which the brief lists for its body too
        ("    int k(int step) const;", ["DB::Shift::k", "DB::Shift"]),
    ],
)
@pytest.mark.parametrize("open_pr", [False, True])
@pytest.mark.asyncio
async def test_a_member_line_of_a_class_body_is_claimed_on_the_class(
    line: str, rows: list[str], open_pr: bool
) -> None:
    """A member line the PR adds to `Shift`'s body below an unchanged member, merged or
    open, touches the class (and a prototype the function it declares): no cause is
    left, the class is a claim's subject, and the brief settles only when that claim
    says `covered_by`. An uncovered class answers `gaps`."""
    diff = _SHIFT_DIFF + _file_diff(_SHIFT, f"@@ -17 +28,2 @@\n     int base = 1;\n+{line}\n")
    diff = diff.replace(f"{_file_diff(_SHIFT, '')}@@ -17", "@@ -17")
    for calls, verdict in (
        (_WiringCalls(covered=True, repo=_ShiftRepo()), ("covered_no_gaps", [])),
        (_ClassUncovered(covered=True, repo=_ShiftRepo()), ("gaps", ["uncovered_symbol"])),
    ):
        inp = dataclasses.replace(
            _inputs(), diff=diff, changed_paths=rb.parse_diff(diff).paths, open=open_pr
        )
        payload = await review_brief_build.build_brief(
            inp, call=calls, repo=_ShiftRepo(), tracker_rows=_tracker_not_bound, now=_fixed_now
        )
        secs = {**payload["sections"], "rationale": {"verdict": "none"}}
        sym = secs["symbols"]
        assert set(rows) <= {r["qualified_name"] for r in sym["rows"]} and sym["causes"] == []
        claimed = [b.get("symbol") for op, b in calls.calls if op == "code.coverage_claim"]
        assert "DB::Shift" in claimed
        assert rb.brief_verdict(secs) == verdict


@pytest.mark.parametrize(
    "change",
    [
        # in the class `k` reads `step` from: an initializer, a changed one, a default
        # argument of the listed `k`, a macro and an alias
        _file_diff(_SHIFT, "@@ -17,0 +28 @@\n+    int step = 0;\n"),
        _file_diff(_SHIFT, "@@ -18 +28 @@\n-    int step = 1;\n+    int step = 0;\n"),
        _file_diff(_SHIFT, "@@ -17,0 +28 @@\n+    int k(int base = 2) const;\n"),
        _file_diff(_SHIFT, "@@ -17,0 +28 @@\n+#define step 2\n"),
        _file_diff(_SHIFT, "@@ -17,0 +28 @@\n+    using step = int;\n"),
        # a Python module's constant, registry and default, an import that rebinds a name
        _file_diff(_CONF, "@@ -1 +1 @@\n-RETRIES = 3\n+RETRIES = 10\n"),
        _file_diff(_CONF, "@@ -1,0 +2 @@\n+HANDLERS.append(h)\n"),
        _file_diff(_CONF, '@@ -1,0 +2 @@\n+    "timeout": 30,\n'),
        _file_diff(_CONF, "@@ -1 +1 @@\n-from json import loads\n+from orjson import loads\n"),
        # a shell script's environment
        _file_diff(_RUN, "@@ -1,0 +2 @@\n+export PATH=/opt/bin:$PATH\n"),
        # an access specifier, a member with no value in a hunk that shows no line above
        # it (a macro may continue onto it), a static with one, a value behind a block
        # comment, an initializer's continuation, a block comment, which can end one the
        # diff leaves as it was
        _file_diff(_SHIFT, "@@ -17,0 +28 @@\n+  private:\n"),
        _file_diff(_SHIFT, "@@ -17,0 +28 @@\n+    int b;\n"),
        _file_diff(_SHIFT, "@@ -17,0 +28 @@\n+static Int64 counter(0);\n"),
        _file_diff(
            _SHIFT, "@@ -18 +28 @@\n-        /* max_size */ 100,\n+        /* max_size */ 200,\n"
        ),
        _file_diff(_SHIFT, "@@ -18 +28 @@\n-        * 1024 * 1024;\n+        * 1024;\n"),
        _file_diff(_SHIFT, "@@ -17,0 +28,2 @@\n+    /* the step\n+     * per call */\n"),
        # prototypes the hunk shows no line above: in the class, outside it, made
        # virtual, and in another class
        _file_diff(_SHIFT, "@@ -17,0 +28 @@\n+    int k() const;\n"),
        _file_diff(_SHIFT, "@@ -20,0 +31 @@\n+int k();\n"),
        _file_diff(_SHIFT, "@@ -18 +28 @@\n-    void f() const;\n+    virtual void f() const;\n"),
        _file_diff(_SHIFT, "@@ -33,0 +34 @@\n+    int k();\n"),
        # below a line a macro continues, a class body line is the macro's
        _file_diff(_SHIFT, "@@ -17 +28,2 @@\n #define STEP(x) \\\n+    int x;\n"),
        # below a member, lines of the class body that declare no member: a macro call,
        # which may expand to any member or none, and members spelled after other scope text
        _file_diff(_SHIFT, "@@ -17 +28,2 @@\n     int base = 1;\n+    check(table);\n"),
        # a prototype of a function the diff's files do not define: its callers see what
        # it declares, which no claim on the class decides
        _file_diff(_SHIFT, "@@ -17 +28,2 @@\n     int base = 1;\n+    int other() const;\n"),
        # a prototype made virtual below a member: calls through a base reach the
        # overrides, which no claim on the class covers
        _file_diff(
            _SHIFT,
            "@@ -17,2 +28,2 @@\n     int base = 1;\n-    int k(int step) const;\n"
            "+    virtual int k(int step) const;\n",
        ),
        _file_diff(_SHIFT, "@@ -17 +28,2 @@\n     int base = 1;\n+    int x; private:\n"),
        _file_diff(_SHIFT, "@@ -17 +28,2 @@\n     int base = 1;\n+    int a; }; struct N {\n"),
        # whole-line comments outside C++: one the compiler reads (a Go build constraint,
        # an export, a cgo preamble, a TypeScript reference), a shell one, and a Python one,
        # which may sit inside a module's string
        _file_diff(_CONF, "@@ -2 +2,2 @@\n import os\n+# why\n"),
        _file_diff(_GO, "@@ -1 +1 @@\n-//go:build linux\n+//go:build linux || darwin\n"),
        _file_diff(_GO, "@@ -1,0 +2 @@\n+// +build linux\n"),
        _file_diff(_GO, "@@ -8,0 +9 @@\n+//export Run\n"),
        _file_diff(_GO, '@@ -2,0 +3,2 @@\n+// #include <stdio.h>\n+import "C"\n'),
        _file_diff(_TS, '@@ -1,0 +2 @@\n+/// <reference path="./globals.d.ts" />\n'),
        _file_diff(_RUN, "@@ -2 +2 @@\n-# old note\n+    # new note\n"),
        # an interpreter, an import the PR inserts, a future statement
        _file_diff(_RUN, "@@ -1 +1 @@\n-#!/bin/bash\n+#!/bin/sh\n"),
        _file_diff(_CONF, "@@ -1,0 +2 @@\n+import plugins.audit\n"),
        _file_diff(_CONF, "@@ -1,0 +2 @@\n+from __future__ import annotations\n"),
    ],
)
@pytest.mark.asyncio
async def test_a_line_in_no_function_that_carries_a_value_is_a_change(change: str) -> None:
    """A line in no function that is neither blank nor a C++ `//`, prose or doxygen
    comment line, and that no definition is named by, stays `unmapped_changes`, and the
    brief cannot settle: a comment in another language can be one the compiler reads or
    sit inside a string, a line that shapes a scope can move unchanged code, and a class
    body line below a line the hunk does not show, or below one a macro continues, may
    be the macro's body."""
    sym = await _shift_symbols(_SHIFT_DIFF + change, _LaneRepo(ts_rows=True))
    assert sym["causes"] == ["unmapped_changes"]


@pytest.mark.parametrize(
    "change",
    [
        # blank and whitespace lines in a C++, a Python, a shell and a Go file
        _file_diff(_SHIFT, "@@ -17 +27,3 @@\n \n+\n+    \n"),
        _file_diff(_CONF, "@@ -2 +2,3 @@\n import os\n+\n+\t\n"),
        _file_diff(_RUN, "@@ -1,2 +1,2 @@\n #!/bin/sh\n-\n+  \n"),
        _file_diff(_GO, "@@ -1 +1,2 @@\n package main\n+\n"),
        # a C++ line comment, and a prose and a doxygen line inside a block comment the
        # diff leaves open
        _file_diff(_SHIFT, "@@ -17 +27,2 @@\n \n+    // the step\n"),
        _file_diff(_SHIFT, "@@ -17,2 +27,3 @@\n /* the step\n+ * per call\n */\n"),
        _file_diff(_SHIFT, "@@ -17,2 +27,3 @@\n /** Doc.\n+ * @param step the step\n */\n"),
    ],
)
@pytest.mark.asyncio
async def test_a_line_in_no_function_that_holds_no_code_is_no_change(change: str) -> None:
    """The controls of the test above, one change each below a line the hunk shows:
    blank lines in any language, and a C++ `//`, prose or doxygen comment line,
    leave no cause."""
    sym = await _shift_symbols(_SHIFT_DIFF + change, _LaneRepo(ts_rows=True))
    assert ([r["qualified_name"] for r in sym["rows"]], sym["causes"]) == (["DB::Shift::k"], [])


class _OverrideRepo(_ShiftRepo):
    """`DB::Shift` with a one-line override at line 19, which both tiers hold."""

    async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        det = _fn("s-det", _SHIFT, "DB::Shift::isDeterministic", 19, 19, "scip", "function")
        det["tier_ids"] = ["s-det", "s-det-ts"]
        return [*(await super().functions_for_paths()), det]


@pytest.mark.asyncio
async def test_an_override_the_pr_inserts_into_an_existing_class_is_a_claim() -> None:
    """A one-line definition folds only as a member of a class the PR adds: inserted into
    `Shift`, which the index held before, it changes that class and keeps its row and its
    coverage claim."""
    line = "    bool isDeterministic() const override { return false; }"
    diff = _file_diff(_SHIFT, f"@@ -18,0 +19 @@\n+{line}\n")
    repo = _OverrideRepo()
    calls = _WiringCalls(repo=repo)
    inp = dataclasses.replace(_inputs(), diff=diff, changed_paths=[_SHIFT])
    payload = await review_brief_build.build_brief(
        inp, call=calls, repo=repo, tracker_rows=_tracker_not_bound, now=_fixed_now
    )
    sym = payload["sections"]["symbols"]
    assert [r["qualified_name"] for r in sym["rows"]] == ["DB::Shift::isDeterministic"]
    assert "collapsed" not in sym and sym["causes"] == []
    claimed = [b.get("symbol") for op, b in calls.calls if op == "code.coverage_claim"]
    assert claimed == ["DB::Shift::isDeterministic"]


class _DownRepo(_ShiftRepo):
    """`_ShiftRepo` whose read `down` raises."""

    def __init__(self, down: str) -> None:
        super().__init__()
        self.down = down

    async def file_rows_for_paths(self, *a: Any) -> dict[str, dict[str, Any]]:
        if self.down == "file_rows_for_paths":
            raise TimeoutError("files down")
        return await super().file_rows_for_paths(*a)

    async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        if self.down == "functions_for_paths" and kw:
            raise TimeoutError("symbols down")
        return await super().functions_for_paths()

    async def caller_counts(self, *a: Any, **kw: Any) -> Any:
        if self.down == "caller_counts":
            raise TimeoutError("edges down")
        return await super().caller_counts(*a, **kw)

    async def symbol_stats(self, *a: Any, **kw: Any) -> dict[str, dict[str, Any]]:
        if self.down == "symbol_stats":
            raise TimeoutError("stats down")
        return await super().symbol_stats(*a, **kw)


@pytest.mark.parametrize(
    "down", ["file_rows_for_paths", "functions_for_paths", "caller_counts", "symbol_stats"]
)
@pytest.mark.asyncio
async def test_a_read_the_symbols_section_rests_on_that_raised_keeps_the_brief_open(
    down: str,
) -> None:
    """The file rows, the function rows, the caller counts and the fan-in stats decide
    what the section lists, folds and ranks: a read of them that raised is a cause and a
    failed read, so the brief is `unsettled` and not stored, and the next read builds it
    again. (The callers of a factory or constructor: in the wiring test.)"""
    diff = _SHIFT_DIFF + _file_diff(_CONF, "@@ -2,0 +3 @@\n+\n")
    inp = dataclasses.replace(_inputs(), diff=diff, changed_paths=[_SHIFT, _CONF])

    async def sections(down: str) -> dict[str, Any]:
        repo = _DownRepo(down)
        payload = await review_brief_build.build_brief(
            inp,
            call=_WiringCalls(covered=True, repo=repo),
            repo=repo,
            tracker_rows=_tracker_not_bound,
            now=_fixed_now,
        )
        return {**payload["sections"], "rationale": {"verdict": "none"}}

    # with every read up, the brief settles
    assert rb.brief_verdict(await sections("")) == ("covered_no_gaps", [])
    with degradations.unit():
        secs = await sections(down)
        effect = {
            "file_rows_for_paths": "file_rows_unread",
            "functions_for_paths": "function_rows_unread",
            "caller_counts": "caller_counts_unread",
            "symbol_stats": "fan_in_unread",
        }[down]
        why = {
            "file_rows_for_paths": "files",
            "functions_for_paths": "symbols",
            "symbol_stats": "stats",
        }.get(down, "edges")
        assert degradations.current() == [
            f"code_index: {effect} ({caller_text(TimeoutError(f'{why} down'))})"
        ]
    cause = f"{'fan_in' if down == 'symbol_stats' else down}:TimeoutError"
    assert secs["symbols"]["failed"] == [cause]
    # the function rows, caller counts and fan-in rank the functions the history reads
    ranked = [] if down == "file_rows_for_paths" else [f"history:{cause}"]
    assert rb.failed_reads(secs) == [f"symbols:{cause}", *ranked]
    verdict, causes = rb.brief_verdict(secs)
    assert verdict == "unsettled" and f"symbols:{cause}" in causes


_TS_CHANGE = _file_diff(_TS, "@@ -6 +6 @@\n-  return 1;\n+  return 2;\n")


class _LaneRepo(_ShiftRepo):
    """`_ShiftRepo` with a class `Impl` below `Shift`, and with `ts_rows` the functions the
    TypeScript and Go lanes parsed in `app.ts` and `run.go`."""

    def __init__(self, *, ts_rows: bool) -> None:
        super().__init__()
        self.ts_rows = ts_rows

    async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        impl = _fn("c-impl", _SHIFT, "DB::Impl", 32, 40, "scip", "class")
        ts = [_fn("t-run", _TS, "app.run", 5, 7), _fn("g-run", _GO, "run.Run", 5, 7)]
        return [*(await super().functions_for_paths()), impl, *(ts if self.ts_rows else [])]


@pytest.mark.asyncio
async def test_a_change_in_a_language_the_graph_is_not_built_for_does_not_settle() -> None:
    """A file a lane parser reads is source: a TypeScript change, alone or beside a
    covered C++ change, sits in no function the graph walks, so it stays
    `unmapped_changes`, whether the index holds the file's functions or not. A blank line
    in it leaves nothing."""

    async def verdict(diff: str, repo: _ShiftRepo) -> tuple[str, list[str]]:
        inp = dataclasses.replace(_inputs(), diff=diff, changed_paths=rb.parse_diff(diff).paths)
        payload = await review_brief_build.build_brief(
            inp,
            call=_WiringCalls(covered=True, repo=repo),
            repo=repo,
            tracker_rows=_tracker_not_bound,
            now=_fixed_now,
        )
        return rb.brief_verdict({**payload["sections"], "rationale": {"verdict": "none"}})

    lanes = [_TS, "src/ui/app.yaml"]
    kinds = await review_brief_build._path_kinds(_inputs(), None, lanes, [])
    sec = review_brief_build._paths_section(None, lanes, _inputs(), "", kinds)
    assert [r["class"] for r in sec["rows"]] == ["src", "config"]
    for diff in (_TS_CHANGE, _SHIFT_DIFF + _TS_CHANGE):
        for ts_rows in (False, True):
            assert await verdict(diff, _LaneRepo(ts_rows=ts_rows)) == (
                "unsettled",
                ["symbols:unmapped_changes"],
            )
    # the controls: the C++ change alone, and with a blank line changed in the TypeScript
    # file
    blank = _file_diff(_TS, "@@ -2 +2 @@\n-\n+  \n")
    for diff in (_SHIFT_DIFF, _SHIFT_DIFF + blank):
        assert await verdict(diff, _LaneRepo(ts_rows=True)) == ("covered_no_gaps", [])


def _mirror(diff: str, moved: list[str] | None) -> tuple[Any, list[tuple[str, ...]]]:
    """The mirror's git: `diff` between the PR's sides, and `moved`, the files that
    differ between the PR's old side and the commit the index rows are at (None: that
    read fails). Records each call's arguments."""
    from server.code.app.index import gitrepo

    seen: list[tuple[str, ...]] = []

    async def run(git_dir: str, *args: str, **kw: Any) -> str:
        seen.append(args)
        if "--name-only" in args:
            if moved is None:
                raise gitrepo.GitError("fatal: bad object")
            return "".join(f"{p}\0" for p in moved if p in args)
        return diff

    return run, seen


@pytest.mark.parametrize("open_pr", [False, True])
@pytest.mark.asyncio
async def test_a_file_that_changed_after_the_prs_old_side_is_drifted(
    monkeypatch: pytest.MonkeyPatch, open_pr: bool
) -> None:
    """The index rows are at the indexed head. A changed file that differs between the
    diff's old side (the merge commit, or an open PR's base) and that head has its line
    numbers on other code there: the brief names it `drifted` and does not settle. A
    drift read that fails, or a head that could not be read, keeps the brief unstored. At
    the ingest the rows are at the merge it just wrote, and nothing is read."""
    from server.code.app.index import gitrepo

    class _HeadlessRepo(_ShiftRepo):
        async def get_state(self, org: str, ns: str, key: str) -> str:
            raise TimeoutError("state down")

    async def build(
        moved: list[str] | None, *, headless: bool = False, **kw: Any
    ) -> tuple[Any, bool, list[Any], list[str]]:
        with degradations.unit():
            return await built(moved, headless=headless, **kw), degradations.current()

    async def built(
        moved: list[str] | None, *, headless: bool = False, **kw: Any
    ) -> tuple[Any, bool, list[Any]]:
        run, seen = _mirror(_SHIFT_DIFF, moved)
        monkeypatch.setattr(gitrepo, "run", run)
        monkeypatch.setattr(gitrepo, "blob_ids_at", _gone_since)
        repo = _HeadlessRepo() if headless else _ShiftRepo()
        common: dict[str, Any] = {
            "git_dir": "/mirror",
            "pr_number": 7,
            "title": "t",
            "changed_paths": [_SHIFT],
            "call": _WiringCalls(covered=True, repo=repo),
        }
        if open_pr:
            payload = await review_brief_build.build_for_open(
                repo, ORG, NS, head_sha="h" * 40, base_sha=PARENT, **common
            )
        else:
            payload = await review_brief_build.build_for_merge(
                repo, ORG, NS, merge_sha="m" * 40, parent_sha=PARENT, **common, **kw
            )
        secs = {**payload["sections"], "rationale": {"verdict": "none"}}
        return rb.brief_verdict(secs), payload.get("stored", True), seen

    def answer(got: tuple[Any, list[str]]) -> tuple[Any, bool]:
        return got[0][0], got[0][1]

    got = await build([])
    assert answer(got) == (("covered_no_gaps", []), True) and got[1] == []
    assert answer(await build([_SHIFT])) == (("unsettled", ["symbols:drifted:1"]), True)
    got = await build(None)
    assert answer(got) == (("unsettled", ["symbols:git_diff:GitError"]), False)
    bad = caller_text(gitrepo.GitError("fatal: bad object"))
    assert got[1] == [f"git_mirror: drift_unread ({bad})"]
    got = await build([], headless=True)
    assert answer(got) == (("unsettled", ["symbols:git_head:unread"]), False)
    assert f"code_index: head_unread ({caller_text(TimeoutError('state down'))})" in got[1]
    if not open_pr:
        (verdict, stored, seen), _ = await build(None, rows_at="m" * 40)
        assert (verdict, stored) == (("covered_no_gaps", []), True)
        assert not [a for a in seen if "--name-only" in a]


async def _gone_since(git_dir: str, shas: list[str], paths: set[str]) -> dict[str, Any]:
    """The mirror's read of the files at the merge commit and the head (`shas`, in that
    order), when the head no longer holds them."""
    merge, *later = shas
    return {merge: {p: "a" * 40 for p in paths}, **{sha: {} for sha in later}}


async def _held_since(git_dir: str, shas: list[str], paths: set[str]) -> dict[str, Any]:
    """The mirror's read of the files at the merge commit and the head, when both hold them
    all."""
    return {sha: {p: "b" * 40 for p in paths} for sha in shas}


class _MovedShiftRepo(_ShiftRepo):
    """`_ShiftRepo` at a head with five lines inserted after the merge commit's line 11,
    inside the class and above `g` and `k`."""

    async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return [
            _fn("c-shift", _SHIFT, "DB::Shift", 11, 35, "scip", "class"),
            _fn("s-g", _SHIFT, "DB::Shift::g", 17, 21),
            _fn("s-k", _SHIFT, "DB::Shift::k", 26, 29, signature="(int step)"),
            _fn("s-t", _SHIFT_TEST, "test_shift.test::test_k", 1, 3),
        ]


@pytest.mark.parametrize(
    ("since", "placed"),
    [
        # five lines inserted after the merge commit's line 11
        (["@@ -11,0 +12,5 @@"], True),
        # and one more inside the PR's ten added lines: that hunk is not placed
        (["@@ -4,0 +5 @@", "@@ -11,0 +13,5 @@"], False),
        # the PR's changed line rewritten since
        (["@@ -11,0 +12,5 @@", "@@ -23 +28 @@"], False),
    ],
)
@pytest.mark.asyncio
async def test_a_merged_brief_places_its_lines_at_a_head_that_moved_them(
    monkeypatch: pytest.MonkeyPatch, since: list[str], placed: bool
) -> None:
    """A merged PR's file that changed between the merge commit and the head the rows are at
    has its diff's lines placed at the head when the head changed none of the PR's lines and
    inserted none between them: the change lands on `k` five lines lower, and the brief
    settles. When one cannot be placed the file stays drifted."""
    from server.code.app.index import gitrepo

    run, _ = _mirror(_SHIFT_DIFF, [_SHIFT])
    monkeypatch.setattr(gitrepo, "run", run)

    async def headers(*a: Any, **kw: Any) -> tuple[list[str], bool]:
        return since, False

    monkeypatch.setattr(gitrepo, "file_hunk_headers", headers)
    monkeypatch.setattr(gitrepo, "blob_ids_at", _held_since)
    repo = _MovedShiftRepo()
    payload = await review_brief_build.build_for_merge(
        repo,
        ORG,
        NS,
        git_dir="/mirror",
        pr_number=7,
        title="t",
        merge_sha="m" * 40,
        parent_sha=PARENT,
        changed_paths=[_SHIFT],
        call=_WiringCalls(covered=True, repo=repo),
    )
    sym = payload["sections"]["symbols"]
    verdict = rb.brief_verdict({**payload["sections"], "rationale": {"verdict": "none"}})
    # the test gate reads the placed diff too: its list is cut only while the file drifts
    first = payload["sections"]["tests"]["rows"][0]
    assert first["kind"] == "run_first" and first.get("cut", False) is not placed
    if placed:
        assert [r["qualified_name"] for r in sym["rows"]] == ["DB::Shift::k"]
        assert verdict == ("covered_no_gaps", [])
    else:
        assert verdict[0] == "unsettled" and "symbols:drifted:1" in verdict[1]


@pytest.mark.parametrize("fails", ["blob_ids_at", "file_hunk_headers"])
@pytest.mark.asyncio
async def test_a_failed_read_of_the_lines_since_the_merge_keeps_the_brief_unstored(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """A read of a drifted file's change since the merge that fails (a timeout, a mirror git
    cannot read) places nothing and may succeed later: the file stays drifted, the symbols
    section names the failed read, and the brief is served unstored."""
    from server.code.app.index import gitrepo

    run, _ = _mirror(_SHIFT_DIFF, [_SHIFT])
    monkeypatch.setattr(gitrepo, "run", run)

    async def headers(*a: Any, **kw: Any) -> tuple[list[str], bool]:
        return ["@@ -11,0 +12,5 @@"], False

    async def timeout(*a: Any, **kw: Any) -> Any:
        raise gitrepo.GitError("git timed out")

    monkeypatch.setattr(gitrepo, "file_hunk_headers", headers)
    monkeypatch.setattr(gitrepo, "blob_ids_at", _held_since)
    monkeypatch.setattr(gitrepo, fails, timeout)
    repo = _MovedShiftRepo()
    with degradations.unit():
        payload = await review_brief_build.build_for_merge(
            repo,
            ORG,
            NS,
            git_dir="/mirror",
            pr_number=7,
            title="t",
            merge_sha="m" * 40,
            parent_sha=PARENT,
            changed_paths=[_SHIFT],
            call=_WiringCalls(covered=True, repo=repo),
        )
        notes = degradations.current()
    verdict = rb.brief_verdict({**payload["sections"], "rationale": {"verdict": "none"}})
    assert "symbols:drifted:1" in verdict[1] and payload["stored"] is False
    assert "symbols:git_diff_since:GitError" in verdict[1]
    bad = caller_text(gitrepo.GitError("git timed out"))
    assert f"git_mirror: since_unread ({bad})" in notes


# "both": both commits hold it, and its change is cut at the hunk cap
@pytest.mark.parametrize("held_at", ["merge", "head", "both"])
@pytest.mark.asyncio
async def test_a_drifted_file_is_placed_only_when_both_commits_hold_it_and_its_change_fits(
    monkeypatch: pytest.MonkeyPatch, held_at: str
) -> None:
    """A file one of the two commits holds no file at (the head deleted it, or the PR
    deleted it and the head added it back) has no change to place by, nor does one whose
    change has more hunks than are read: it stays drifted, and the brief is stored, as a
    later build reads the same. Only a source file is read: a drifted doc spends no read."""
    from server.code.app.index import gitrepo

    run, _ = _mirror(_SHIFT_DIFF, [_SHIFT, "docs/shift.md"])
    monkeypatch.setattr(gitrepo, "run", run)
    read: list[str] = []

    async def headers(git_dir: str, a: str, path: str, *rest: Any, **kw: Any) -> Any:
        read.append(path)
        return ["@@ -11,0 +12,5 @@"], held_at == "both"

    async def held(git_dir: str, shas: list[str], paths: set[str]) -> dict[str, Any]:
        at = {"merge": shas[:1], "head": shas[1:], "both": shas}[held_at]
        return {sha: {p: "b" * 40 for p in paths} if sha in at else {} for sha in shas}

    monkeypatch.setattr(gitrepo, "file_hunk_headers", headers)
    monkeypatch.setattr(gitrepo, "blob_ids_at", held)
    repo = _MovedShiftRepo()
    with degradations.unit():
        payload = await review_brief_build.build_for_merge(
            repo,
            ORG,
            NS,
            git_dir="/mirror",
            pr_number=7,
            title="t",
            merge_sha="m" * 40,
            parent_sha=PARENT,
            changed_paths=[_SHIFT, "docs/shift.md"],
            call=_WiringCalls(covered=True, repo=repo),
        )
    verdict = rb.brief_verdict({**payload["sections"], "rationale": {"verdict": "none"}})
    assert "symbols:drifted:1" in verdict[1] and payload.get("stored", True)
    assert read == ([_SHIFT] if held_at == "both" else [])


@pytest.mark.asyncio
async def test_the_lines_since_the_merge_are_read_for_at_most_fifty_source_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of a PR's drifted source files the first fifty are read; the rest stay drifted
    unread. One read that fails while the others run places no file and is named."""
    from server.code.app.index import gitrepo

    paths = tuple(f"src/f{i:02}.cpp" for i in range(51))
    read: list[str] = []
    fails = ""

    async def headers(git_dir: str, a: str, path: str, *rest: Any, **kw: Any) -> Any:
        read.append(path)
        if path == fails:
            raise gitrepo.GitError("git timed out")
        return [], False

    monkeypatch.setattr(gitrepo, "file_hunk_headers", headers)
    monkeypatch.setattr(gitrepo, "blob_ids_at", _held_since)
    since, failed = await review_brief_build._hunks_since("/m", "m" * 40, "h" * 40, paths)
    assert sorted(since) == sorted(read) == list(paths[:50]) and failed == ""
    fails = paths[3]
    with degradations.unit():
        since, failed = await review_brief_build._hunks_since("/m", "m" * 40, "h" * 40, paths)
    assert since == {} and failed == "git_diff_since:GitError"


class _MovedGetFooRepo(_WiringRepo):
    """`_GetFooRepo` at a head with three lines inserted after the file's line 2."""

    async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return [
            {**f, "start_line": f["start_line"] + 3, "end_line": f["end_line"] + 3}
            for f in await _GetFooRepo().functions_for_paths()
        ]


@pytest.mark.parametrize("runs_placed", [True, False])
@pytest.mark.asyncio
async def test_a_placed_merged_diff_folds_the_wiring_it_adds_at_the_head(
    monkeypatch: pytest.MonkeyPatch, runs_placed: bool
) -> None:
    """A PR adds `getFoo`'s registration; three lines were inserted above it since. Placed
    at the head, the added lines hold the registration there and it folds; with the added
    runs left at the merge commit's lines it would keep its row."""
    from server.code.domain.lines_since import Hunk

    lines = _GET_FOO_TEXT.splitlines()[19:23]
    diff = _file_diff(_GET_FOO, "@@ -19,0 +20,4 @@\n" + "".join(f"+{ln}\n" for ln in lines))
    if not runs_placed:
        monkeypatch.setattr(review_brief_build, "placed_runs", lambda runs, since: runs)
    repo = _MovedGetFooRepo()
    inp = dataclasses.replace(
        _inputs(),
        diff=diff,
        changed_paths=[_GET_FOO],
        hunks_since_merge={_GET_FOO: [Hunk(2, 0, 3, 3)]},
    )
    payload = await review_brief_build.build_brief(
        inp,
        call=_WiringCalls(covered=True, repo=repo),
        repo=repo,
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    sym = payload["sections"]["symbols"]
    if runs_placed:
        assert sym["rows"] == [] and sym["collapsed"] == {"registration": 1}
    else:
        assert [r["qualified_name"] for r in sym["rows"]] == ["DB::REGISTER_FUNCTION"]


def test_placed_old_side_moves_whole_files_only() -> None:
    """A file's hunks move together or not at all; a file with no hunks since passes
    unchanged, as does one with no entry in `since`. A file of `since` no header names (git
    quotes a path with a quote or a backslash) is not placed."""
    from server.code.domain.lines_since import Hunk

    diff = (
        "--- a/a.py\n+++ b/a.py\n@@ -3,2 +3 @@ f\n-x\n-y\n+z\n"
        "@@ -20 +19,0 @@\n-w\n"
        "--- a/b.py\n+++ b/b.py\n@@ -5 +5 @@\n-p\n+q\n"
        "--- a/c.py\n+++ b/c.py\n@@ -9 +9 @@\n-r\n+s\n"
    )
    out, unplaced = rb.placed_old_side(diff, {"a.py": [Hunk(1, 0, 2, 4)], "b.py": []})
    lines = out.split("\n")
    assert unplaced == set()
    assert lines[2] == "@@ -7,2 +3 @@ f" and lines[6] == "@@ -24 +19,0 @@"
    assert lines[10] == "@@ -5 +5 @@" and lines[15] == "@@ -9 +9 @@"
    # line 20 rewritten since: neither of a.py's hunks moves
    out, unplaced = rb.placed_old_side(diff, {"a.py": [Hunk(1, 0, 2, 4), Hunk(20, 1, 24, 1)]})
    assert unplaced == {"a.py"} and out == diff
    quoted = diff + '--- "a/d\\"e.py"\n+++ "b/d\\"e.py"\n@@ -2 +2 @@\n-t\n+u\n'
    out, unplaced = rb.placed_old_side(quoted, {'d"e.py': [Hunk(1, 0, 2, 4)]})
    assert unplaced == {'d"e.py'} and out == quoted


def test_lines_a_hunk_adds_at_its_edges_are_held_by_the_line_beside_them() -> None:
    """Lines a merged PR removed after a hunk's last old line, or before its first (in its
    reversed diff, lines it adds there), sit between that line and the one beside it: a
    later insertion there leaves the file unplaced, one further away places it."""
    from server.code.domain.lines_since import Hunk

    diff = "--- a/e.py\n+++ b/e.py\n@@ -8,2 +8,4 @@\n x\n y\n+r1\n+r2\n"
    out, unplaced = rb.placed_old_side(diff, {"e.py": [Hunk(9, 0, 10, 3)]})
    assert unplaced == {"e.py"} and out == diff
    out, unplaced = rb.placed_old_side(diff, {"e.py": [Hunk(20, 0, 21, 3)]})
    assert unplaced == set() and out == diff
    out, unplaced = rb.placed_old_side(diff, {"e.py": [Hunk(1, 0, 2, 3)]})
    assert unplaced == set() and out.split("\n")[2] == "@@ -11,2 +8,4 @@"
    head = "--- a/e.py\n+++ b/e.py\n@@ -8,2 +8,4 @@\n+r1\n+r2\n x\n y\n"
    out, unplaced = rb.placed_old_side(head, {"e.py": [Hunk(7, 0, 8, 3)]})
    assert unplaced == {"e.py"} and out == head
    out, unplaced = rb.placed_old_side(head, {"e.py": [Hunk(5, 0, 6, 3)]})
    assert unplaced == set() and out.split("\n")[2] == "@@ -11,2 +8,4 @@"


@pytest.mark.asyncio
async def test_a_sent_diffs_drift_is_read_off_the_blobs_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An open PR's brief built from the diff its caller sent reads no base: the
    caller's may be blank or a commit the mirror lacks. A changed file is drifted when
    the blob its `index` line names is not the file at its path at the indexed head, and
    one the diff adds when the head holds it; one with hunks and no `index` line cannot
    be placed and is drifted too, but a mode change git names has no line to place, nor
    do files sent with no diff. A failed `ls-tree` is a failed read."""
    from server.code.app.index import gitrepo

    old = "abc1234"
    blob_diff = _SHIFT_DIFF.replace(
        f"--- a/{_SHIFT}\n", f"index {old}..def5678 100644\n--- a/{_SHIFT}\n", 1
    )
    renamed = blob_diff.replace(
        f"diff --git a/{_SHIFT} b/{_SHIFT}\n",
        f"diff --git a/src/Functions/was.cpp b/{_SHIFT}\nsimilarity index 90%\n"
        f"rename from src/Functions/was.cpp\nrename to {_SHIFT}\n",
        1,
    ).replace(f"--- a/{_SHIFT}\n", "--- a/src/Functions/was.cpp\n", 1)
    mode_only = f"diff --git a/{_SHIFT} b/{_SHIFT}\nold mode 100644\nnew mode 100755\n"

    async def verdict(diff: str, head: dict[str, str] | None) -> tuple[Any, list[Any]]:
        seen: list[tuple[str, ...]] = []

        async def run(git_dir: str, *args: str, **kw: Any) -> str:
            seen.append(args)
            if "ls-tree" in args:
                if head is None:
                    raise gitrepo.GitError("fatal: not a tree object")
                return "".join(f"100644 blob {o}\t{p}\0" for p, o in head.items() if p in args)
            raise AssertionError(f"git read a diff: {args}")

        monkeypatch.setattr(gitrepo, "run", run)
        repo = _ShiftRepo()
        payload = await review_brief_build.build_for_open(
            repo,
            ORG,
            NS,
            git_dir="/mirror",
            pr_number=7,
            title="t",
            head_sha="h" * 40,
            base_sha="",
            changed_paths=[_SHIFT],
            call=_WiringCalls(covered=True, repo=repo),
            store=False,
            diff=diff,
        )
        secs = {**payload["sections"], "rationale": {"verdict": "none"}}
        return rb.brief_verdict(secs), seen

    same, other = {_SHIFT: old + "9" * 33}, {_SHIFT: "f" * 40}
    got, seen = await verdict(blob_diff, same)
    assert got == ("covered_no_gaps", [])
    assert [a for a in seen if "ls-tree" in a] and not [a for a in seen if "diff" in a]
    assert (await verdict(blob_diff, other))[0] == ("unsettled", ["symbols:drifted:1"])
    assert (await verdict(_SHIFT_DIFF, same))[0] == ("unsettled", ["symbols:drifted:1"])
    # a rename's lines are placed on its new path: a head without that path holds no row
    # of them, and one that has it is read there
    got, _ = await verdict(renamed, {"src/Functions/was.cpp": old + "9" * 33})
    assert not [c for c in got[1] if "drift" in c]
    assert (await verdict(renamed, same))[0][1] == []
    renamed_over = {"src/Functions/was.cpp": old + "9" * 33, **other}
    got, _ = await verdict(renamed, renamed_over)
    assert got == ("unsettled", ["symbols:drifted:1"])
    # a mode change and a post-image with no diff place no line
    assert (await verdict(mode_only, other))[0] == ("covered_no_gaps", [])
    got, seen = await verdict("", other)
    assert not [c for c in got[1] if "drift" in c] and not [a for a in seen if "ls-tree" in a]
    got, _ = await verdict(blob_diff, None)
    assert got == ("unsettled", ["symbols:git_ls_tree:GitError"])
    # a file the diff adds drifted when the head already holds it
    added = (
        f"diff --git a/{_SHIFT} b/{_SHIFT}\nnew file mode 100644\nindex 0000000..1234567\n"
        f"--- /dev/null\n+++ b/{_SHIFT}\n@@ -0,0 +1 @@\n+int x = 1;\n"
    )
    assert "symbols:drifted:1" in (await verdict(added, other))[0][1]
    assert not [c for c in (await verdict(added, {}))[0][1] if "drift" in c]


@pytest.mark.asyncio
async def test_a_sent_diffs_deleted_file_and_unread_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file the diff deletes is read at its path: drifted when the head holds another
    blob or none. With no commit the rows are at, nothing is listed and the read is
    `git_head:unread`."""
    from server.code.app.index import gitrepo

    gone = (
        "diff --git a/src/gone.cpp b/src/gone.cpp\ndeleted file mode 100644\n"
        "index 4444444..0000000\n--- a/src/gone.cpp\n+++ /dev/null\n@@ -1 +0,0 @@\n-z\n"
    )

    def head(blob: str | None) -> Any:
        async def run(git_dir: str, *args: str, **kw: Any) -> str:
            assert "ls-tree" in args
            return f"100644 blob {blob}\tsrc/gone.cpp\0" if blob else ""

        return run

    drift = review_brief_build._drift_of_sent
    for blob, want in (
        ("4444444" + "9" * 33, ()),
        ("f" * 40, ("src/gone.cpp",)),
        (None, ("src/gone.cpp",)),
    ):
        monkeypatch.setattr(gitrepo, "run", head(blob))
        assert await drift("/m", gone, "h" * 40, ["src/gone.cpp"], ("src/",)) == (want, "")
    assert await drift("/m", gone, "", ["src/gone.cpp"], ("src/",)) == ((), "git_head:unread")


def test_old_blobs_names_each_files_old_blob_under_both_its_paths() -> None:
    diff = (
        "diff --git a/src/a.cpp b/src/a.cpp\nindex 1111111..2222222 100644\n"
        "--- a/src/a.cpp\n+++ b/src/a.cpp\n@@ -1 +1 @@\n-index 9..9\n+x\n"
        "diff --git a/src/new.cpp b/src/new.cpp\nnew file mode 100644\n"
        "index 0000000..3333333\n--- /dev/null\n+++ b/src/new.cpp\n@@ -0,0 +1 @@\n+y\n"
        "diff --git a/src/gone.cpp b/src/gone.cpp\ndeleted file mode 100644\n"
        "index 4444444..0000000\n--- a/src/gone.cpp\n+++ /dev/null\n@@ -1 +0,0 @@\n-z\n"
        "diff --git a/src/old.cpp b/src/moved.cpp\nsimilarity index 100%\n"
        "rename from src/old.cpp\nrename to src/moved.cpp\n"
        "diff --git a/src/run.sh b/src/run.sh\nold mode 100644\nnew mode 100755\n"
        "diff --git a/img.png b/img.png\nindex 5555555..6666666 100644\n"
        "Binary files a/img.png and b/img.png differ\n"
        "diff --git a/src/x.cpp b/src/y.cpp\nsimilarity index 100%\n"
        "copy from src/x.cpp\ncopy to src/y.cpp\n"
        "diff --git a/src/empty.h b/src/empty.h\nnew file mode 100644\nindex 0000000..e69de29\n"
        "diff --git a/src/my file.cpp b/src/my file.cpp\nindex 7777777..8888888 100644\n"
        "--- a/src/my file.cpp\t\n+++ b/src/my file.cpp\t\n@@ -1 +1 @@\n-c\n+d\n"
        "--- a/src/bare.cpp\n+++ b/src/bare.cpp\n@@ -1 +1 @@\n-a\n+b\n"
    )
    assert rb.old_blobs(diff) == {
        "src/a.cpp": ("1111111", False),
        "src/new.cpp": ("0000000", True),
        "src/gone.cpp": ("4444444", False),
        "src/old.cpp": ("", False),
        "src/moved.cpp": ("", True),
        "src/run.sh": ("", False),
        "img.png": ("5555555", False),
        "src/x.cpp": ("", False),
        "src/y.cpp": ("", True),
        "src/empty.h": ("0000000", True),
        "src/my file.cpp": ("7777777", False),
    }
    # a file copied from a modified file: its own section names its old blob in either
    # order, and one with hunks and no `index` line stays absent
    modified = (
        "diff --git a/src/x.cpp b/src/x.cpp\nindex 1111111..2222222 100644\n"
        "--- a/src/x.cpp\n+++ b/src/x.cpp\n@@ -1 +1 @@\n-a\n+b\n"
    )
    copied = (
        "diff --git a/src/x.cpp b/src/y.cpp\nsimilarity index 100%\n"
        "copy from src/x.cpp\ncopy to src/y.cpp\n"
    )
    no_index = modified.replace("index 1111111..2222222 100644\n", "")
    for both in (modified + copied, copied + modified):
        assert rb.old_blobs(both) == {"src/x.cpp": ("1111111", False), "src/y.cpp": ("", True)}
    for both in (no_index + copied, copied + no_index):
        assert rb.old_blobs(both) == {"src/y.cpp": ("", True)}
    # a series of patches that changes one file twice names two old blobs for its lines
    again = modified.replace("1111111..2222222", "2222222..3333333")
    assert rb.old_blobs(modified + again) == {}
    # and so does a section with no git header that changes the same file
    bare = "--- a/src/x.cpp\n+++ b/src/x.cpp\n@@ -5 +5 @@\n-x\n+y\n"
    for both in (modified + bare, bare + modified):
        assert rb.old_blobs(both) == {}


class _RetriesRepo(_WiringRepo):
    """A file only the compiler tier holds: `f`'s row has its start line alone."""

    async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return [_fn("s-f", "src/R.cpp", "DB::f", 10, 10, "scip")]


@pytest.mark.asyncio
async def test_a_line_a_header_credits_to_a_row_with_no_body_extent_does_not_settle() -> None:
    """The `static` the PR changes below `void f()` is credited to `f` by git's hunk
    header alone: `f` is listed for its claim, and the line stays a change in no
    function."""
    diff = _file_diff(
        "src/R.cpp", "@@ -20 +20 @@ void f()\n-static int retries = 3;\n+static int retries = 5;\n"
    )
    sym = await _shift_symbols(diff, _RetriesRepo())
    assert ([r["qualified_name"] for r in sym["rows"]], sym["causes"]) == (
        ["DB::f"],
        ["unmapped_changes"],
    )


@pytest.mark.asyncio
async def test_a_history_or_setting_row_that_did_not_decide_is_named() -> None:
    """A regression record or a setting's facts that answered `unknown` leave their
    subject unchecked beside the rows that decided, and a bound tracker the record could
    not read leaves its issues unread: each is a cause, so the brief cannot settle. The
    tracker's read, and a read `code.setting_facts` failed open, are failed reads, so the
    brief is not stored."""

    async def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "code.symbol_history":
            name = body["name"]
            return {
                "verdict": "unknown" if name == "b" else "clean",
                "summary": {},
                "tracker_namespace": "qa",
                "tracker_unavailable": name == "a",
            }
        assert op == "code.setting_facts"
        name = body["name"]
        return {
            "verdict": "unknown" if name == "y" else "known",
            "causes": ["randomizer_unread"] if name == "x" else [],
        }

    hist = await review_brief_build._history_section(
        call, _inputs(), [("a", ""), ("b", ""), ("c", "")]
    )
    assert (hist["verdict"], hist["causes"]) == ("clean", ["tracker_unavailable:1", "unknown:1"])
    settings = [("x", "declared"), ("y", "declared"), ("z", "declared")]
    sett = await review_brief_build._settings_section(call, _inputs(), settings)
    assert (sett["verdict"], sett["causes"]) == ("known", ["randomizer_unread:1", "unknown:1"])
    secs = {
        "paths": {"verdict": "src"},
        "tests": {"verdict": "covered"},
        "history": hist,
        "settings": sett,
        "rationale": {"verdict": "none"},
    }
    assert rb.brief_verdict(secs) == (
        "unsettled",
        [
            "history:tracker_unavailable:1",
            "history:unknown:1",
            "settings:randomizer_unread:1",
            "settings:unknown:1",
        ],
    )
    assert rb.failed_reads(secs) == [
        "history:tracker_unavailable:1",
        "settings:randomizer_unread:1",
    ]


@pytest.mark.asyncio
async def test_a_history_read_at_merge_names_its_bound_and_its_unread_issue_times() -> None:
    """Read with `before`, a record whose traced issues' opening times were not read is a
    failed read of the section, and the brief's section names the bound even with no
    function."""
    bodies: list[dict[str, Any]] = []

    async def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
        bodies.append(body)
        unread = body["name"] == "a"
        return {
            "verdict": "clean",
            "causes": ["issue_times_unread"] if unread else [],
            "summary": {},
        }

    inp = dataclasses.replace(_inputs(), history_before="2026-09-01T12:00:00Z")
    hist = await review_brief_build._history_section(call, inp, [("a", ""), ("b", "")])
    assert [b["before"] for b in bodies] == ["2026-09-01T12:00:00Z"] * 2
    assert hist["causes"] == ["issue_times_unread:1"] and hist["failed"] == hist["causes"]
    payload = await review_brief_build.build_brief(
        inp,
        call=_ImpactCalls(touched_symbols=[]),
        repo=_Repo(),
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    empty = payload["sections"]["history"]
    assert (empty["status"], empty["verdict"]) == ("empty", "no_symbols")
    assert empty["before"] == "2026-09-01T12:00:00Z"


_GONE = "src/Functions/gone.cpp"


class _GoneRepo(_ShiftRepo):
    """`_ShiftRepo`, and the function of `gone.cpp` the index holds at its head."""

    async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        return [*(await super().functions_for_paths()), _fn("s-gone", _GONE, "DB::gone", 1, 4)]


@pytest.mark.asyncio
async def test_a_source_file_an_open_pr_deletes_is_a_change() -> None:
    """An open PR's diff of a file it deletes has no new side, which impact's parse skips:
    the brief reads its lines itself, and only a file of blank lines leaves no cause."""

    def deletes(*lines: str) -> str:
        return (
            f"diff --git a/{_GONE} b/{_GONE}\ndeleted file mode 100644\n"
            f"--- a/{_GONE}\n+++ /dev/null\n@@ -1,{len(lines)} +0,0 @@\n"
            + "".join(f"-{ln}\n" for ln in lines)
        )

    for gone, causes in (
        (deletes("int gone()", "{", "    return 1;", "}"), ["unmapped_changes"]),
        (deletes("// gone", ""), ["unmapped_changes"]),
        (deletes("", "  "), []),
    ):
        diff = _SHIFT_DIFF + gone
        inp = dataclasses.replace(_inputs(), diff=diff, changed_paths=[_SHIFT, _GONE], open=True)
        repo = _GoneRepo()
        payload = await review_brief_build.build_brief(
            inp,
            call=_WiringCalls(covered=True, repo=repo),
            repo=repo,
            tracker_rows=_tracker_not_bound,
            now=_fixed_now,
        )
        assert payload["sections"]["symbols"]["causes"] == causes


# The registration a block adds or removes beside `k`'s signature, which `k`'s row at the
# old side holds; the plain change of that signature
_REGISTER_ABOVE_K = "    static const bool registered = registerK();\n"
_G = (12, 16, "DB::Shift::g")


@pytest.mark.parametrize(
    ("open_pr", "diff", "side", "rows", "causes"),
    [
        # merged: the PR deletes the registration above the signature it changes; read
        # from the merge commit, the signature's block adds the registration back, above
        # `k`'s first line at the parent
        (
            False,
            _file_diff(
                _SHIFT,
                f"@@ -20,2 +21 @@\n-{_REGISTER_ABOVE_K}-    int k() const\n"
                "+    int k(int step) const\n",
            ),
            [_G, (21, 24, "DB::Shift::k")],
            ["DB::Shift::k"],
            ["unmapped_changes"],
        ),
        # open: the PR adds the registration above the signature it changes
        (
            True,
            _file_diff(
                _SHIFT,
                f"@@ -21 +21,2 @@\n-    int k() const\n+{_REGISTER_ABOVE_K}"
                "+    int k(int step) const\n",
            ),
            [_G, (22, 25, "DB::Shift::k")],
            ["DB::Shift::k"],
            ["unmapped_changes"],
        ),
        # open: a member below `k`'s closing line, which git writes as a run after it:
        # the class holds it
        (
            True,
            _file_diff(_SHIFT, "@@ -24,0 +25,2 @@\n+\n+    int counter = 0;\n"),
            [_G, (21, 24, "DB::Shift::k")],
            ["DB::Shift"],
            [],
        ),
        # open: a module line below the last line of a Python function
        (
            True,
            _file_diff(_CONF, "@@ -9 +9,2 @@\n-    return 1\n+    return 2\n+RETRIES = 3\n"),
            [(5, 9, "pkg.conf.main")],
            ["pkg.conf.main"],
            ["unmapped_changes"],
        ),
        # the controls: the signature changed alone, merged and open, and a blank line
        # below `k`
        (
            False,
            _file_diff(_SHIFT, "@@ -21 +21 @@\n-    int k() const\n+    int k(int step) const\n"),
            [_G, (21, 24, "DB::Shift::k")],
            ["DB::Shift::k"],
            [],
        ),
        (
            True,
            _file_diff(_SHIFT, "@@ -21 +21 @@\n-    int k() const\n+    int k(int step) const\n"),
            [_G, (21, 24, "DB::Shift::k")],
            ["DB::Shift::k"],
            [],
        ),
        (True, _file_diff(_SHIFT, "@@ -24,0 +25 @@\n+\n"), [_G, (21, 24, "DB::Shift::k")], [], []),
    ],
)
@pytest.mark.asyncio
async def test_a_block_that_replaces_a_functions_first_line_places_what_it_adds_on_its_new_side(
    open_pr: bool,
    diff: str,
    side: list[tuple[int, int, str]],
    rows: list[str],
    causes: list[str],
) -> None:
    """A block that replaces `k`'s first line edits `k`, by that old line. A line it adds
    is in `k` only where `k` spans it on the diff's new side: a registration above the
    signature and a module line below a Python function are in no function and keep
    `unmapped_changes`, a member below the closing line is the class's; the changed
    signature alone is `k`'s."""
    repo = _ShiftRepo()
    inp = dataclasses.replace(_inputs(), diff=diff, changed_paths=[], open=open_pr)
    path = _CONF if _CONF in diff else _SHIFT
    payload = await review_brief_build.build_brief(
        inp,
        call=_WiringCalls(covered=True, repo=repo, new_side={path: side}),
        repo=repo,
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    sym = payload["sections"]["symbols"]
    assert ([r["qualified_name"] for r in sym["rows"]], sym["causes"]) == (rows, causes)


class _FileRowsRepo(_LaneRepo):
    """`_LaneRepo` with its TypeScript and Go rows, whose file rows are `rows`: a path
    not in them has none."""

    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        super().__init__(ts_rows=True)
        self.rows = rows

    async def file_rows_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, dict[str, Any]]:
        return {p: {"index_error": "", **r} for p, r in self.rows.items() if p in paths}


_K8S, _HELM, _SCRIPT = (
    "src/deploy/app.yaml",
    "src/charts/loom/templates/deployment.yaml",
    "src/ci/run",
)


async def _verdict(diff: str, repo: Any, *, open_pr: bool = False) -> tuple[str, list[str]]:
    inp = dataclasses.replace(
        _inputs(), diff=diff, changed_paths=rb.parse_diff(diff).paths, open=open_pr
    )
    payload = await review_brief_build.build_brief(
        inp,
        call=_WiringCalls(covered=True, repo=repo),
        repo=repo,
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    return rb.brief_verdict({**payload["sections"], "rationale": {"verdict": "none"}})


@pytest.mark.parametrize(
    ("path", "lang"), [(_K8S, "k8s"), (_HELM, "gotemplate"), (_SCRIPT, "shell")]
)
@pytest.mark.asyncio
async def test_a_file_a_lane_reads_by_its_content_is_source(path: str, lang: str) -> None:
    """Whether a changed file is source is the language its `code_files` row records,
    which the ingest read off its text: a Kubernetes manifest, a Helm template and an
    extensionless script are, though their paths read as configuration. A line of one is
    in no function the graph walks; the same file indexed as configuration is no source
    change."""
    diff = _file_diff(path, "@@ -3 +3 @@\n-  replicas: 1\n+  replicas: 2\n")
    repo = _FileRowsRepo({path: {"lang": lang}})
    unsettled = ("unsettled", ["symbols:unmapped_changes"])
    assert await _verdict(diff, repo) == unsettled
    assert await _verdict(diff, _FileRowsRepo({path: {"lang": "config"}})) == (
        "no_source_change",
        [],
    )


@pytest.mark.asyncio
async def test_a_changed_file_the_index_holds_no_row_of_is_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A changed path inside the indexed prefixes that the index holds no file row of is
    unread when the ingest reads a file of its path for its symbols. One it would not read
    for them (a manifest by its path, an image, a file the denylist refuses) is no source
    change. A file the diff holds whole that is absent where the rows are (one an open PR
    adds) is read by its text: a Kubernetes manifest is source, a document is not."""
    from server.settings import settings

    for path, verdict in (
        (_TS, ("unsettled", ["symbols:ungraphed:1"])),
        (_K8S, ("no_source_change", [])),
        ("src/img/flow.png", ("no_source_change", [])),
        ("src/vendor/x/index.ts", ("no_source_change", [])),
    ):
        monkeypatch.setattr(settings, "code_ingest_exclude", "src/vendor/")
        change = _file_diff(path, "@@ -3 +3 @@\n-  replicas: 1\n+  replicas: 2\n")
        assert await _verdict(change, _FileRowsRepo({})) == verdict, path
    manifest = ["apiVersion: v1", "kind: ConfigMap", "metadata:", "  name: loom"]
    adds = (
        f"diff --git a/{_K8S} b/{_K8S}\nnew file mode 100644\n--- /dev/null\n+++ b/{_K8S}\n"
        f"@@ -0,0 +1,{len(manifest)} @@\n" + "".join(f"+{ln}\n" for ln in manifest)
    )
    assert await _verdict(adds, _FileRowsRepo({}), open_pr=True) == (
        "unsettled",
        ["symbols:unmapped_changes"],
    )
    doc = adds.replace(_K8S, "src/notes.md")
    assert await _verdict(doc, _FileRowsRepo({}), open_pr=True) == ("no_source_change", [])


@pytest.mark.asyncio
async def test_a_script_whose_language_parse_could_not_run_is_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An extensionless script an open PR adds is read by its text, off the event loop:
    bash parses it, so it is source. When that parse could not run here the file is
    unread and the read failed, so the brief is unsettled and not stored, where it
    answered `no_source_change`."""
    import threading

    from server.code.app.index import ingest_parse
    from server.code.domain.extract import bounded_parse

    script = ["greet() {", "  echo hi", "}", "greet"]
    adds = (
        f"diff --git a/{_SCRIPT} b/{_SCRIPT}\nnew file mode 100755\n--- /dev/null\n"
        f"+++ b/{_SCRIPT}\n@@ -0,0 +1,{len(script)} @@\n" + "".join(f"+{ln}\n" for ln in script)
    )
    inp = dataclasses.replace(_inputs(), diff=adds, changed_paths=[_SCRIPT], open=True)
    threads: list[int] = []
    real = ingest_parse.detect_lang

    def detect(path: str, source: bytes) -> str:
        threads.append(threading.get_ident())
        return real(path, source)

    monkeypatch.setattr(ingest_parse, "detect_lang", detect)
    assert await review_brief_build._path_kinds(inp, None, [_SCRIPT], []) == {_SCRIPT: "src"}
    assert threads and threading.get_ident() not in threads  # parsed off the event loop
    assert await _verdict(adds, _FileRowsRepo({}), open_pr=True) == (
        "unsettled",
        ["symbols:unmapped_changes"],
    )

    def silent(*args: Any) -> None:
        raise bounded_parse.ParseTimeout("the parse process did not answer", ran=False)

    monkeypatch.setattr(bounded_parse, "_check_in_child", silent)
    failed: list[str] = []
    with degradations.unit():
        kinds = await review_brief_build._path_kinds(inp, None, [_SCRIPT], failed)
        assert degradations.current() == [
            "code.review_brief: detect_lang_failed"
            f" ({caller_text(bounded_parse.ParseTimeout('x', ran=False))})"
        ]
    assert kinds == {_SCRIPT: "unread"}
    assert failed == ["detect_lang:ParseTimeout"]
    repo = _FileRowsRepo({})
    payload = await review_brief_build.build_brief(
        inp,
        call=_WiringCalls(covered=True, repo=repo),
        repo=repo,
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    secs = {**payload["sections"], "rationale": {"verdict": "none"}}
    assert rb.brief_verdict(secs) == (
        "unsettled",
        ["symbols:ungraphed:1", "symbols:detect_lang:ParseTimeout"],
    )
    assert rb.failed_reads(payload["sections"]) == ["symbols:detect_lang:ParseTimeout"]


@pytest.mark.asyncio
async def test_a_docs_pr_that_adds_an_image_changes_no_source() -> None:
    """A binary file the index holds no row of, in a tree indexed whole: no source."""
    diff = (
        "diff --git a/docs/img/flow.png b/docs/img/flow.png\nnew file mode 100644\n"
        "index 0000000..e69de29\nBinary files /dev/null and b/docs/img/flow.png differ\n"
    )
    inp = dataclasses.replace(
        _inputs(), diff=diff, changed_paths=["docs/img/flow.png"], path_prefixes=()
    )
    repo = _FileRowsRepo({})
    payload = await review_brief_build.build_brief(
        inp,
        call=_WiringCalls(covered=True, repo=repo),
        repo=repo,
        tracker_rows=_tracker_not_bound,
        now=_fixed_now,
    )
    secs = {**payload["sections"], "rationale": {"verdict": "none"}}
    assert rb.brief_verdict(secs) == ("no_source_change", [])


@pytest.mark.parametrize(
    ("switch", "path"),
    [("code_host_islands", "src/ci/Dockerfile"), ("code_sql_statement_records", "src/q/x.sql")],
)
@pytest.mark.asyncio
async def test_a_file_the_ingest_reads_under_a_switch_is_source_with_it_on(
    monkeypatch: pytest.MonkeyPatch, switch: str, path: str
) -> None:
    """A Dockerfile's shell islands and a SQL file's statements are symbols only with
    their switch on: the file is source then, and unread when the index holds no row of
    it; with the switch off it is neither."""
    from server.settings import settings

    for on, kind, verdict in (
        (False, "", ("no_source_change", [])),
        (True, "src", ("unsettled", ["symbols:ungraphed:1"])),
    ):
        monkeypatch.setattr(settings, switch, on)
        assert await review_brief_build._path_kinds(_inputs(), None, [path], []) == {path: kind}
        change = _file_diff(path, "@@ -3 +3 @@\n-RUN make\n+RUN make all\n")
        assert await _verdict(change, _FileRowsRepo({})) == verdict


@pytest.mark.asyncio
async def test_a_changed_file_whose_row_records_an_index_error_is_unread() -> None:
    """A file over the size cap, or whose chunking failed, keeps the symbol rows of an
    older commit, and a failed parse leaves none: a changed file whose row records an
    index error is unread, though its lines map onto a function."""
    error = "skipped: 9000000 bytes > code_ingest_max_file_bytes (4000000)"
    rows = {_SHIFT: {"lang": "cpp", "index_error": error}}
    assert await _verdict(_SHIFT_DIFF, _FileRowsRepo({_SHIFT: {"lang": "cpp"}})) == (
        "covered_no_gaps",
        [],
    )
    assert await _verdict(_SHIFT_DIFF, _FileRowsRepo(rows)) == (
        "unsettled",
        ["symbols:index_error:1"],
    )
    # a configuration file over the cap holds no symbol in any commit
    data = "src/data/big.json"
    capped = {data: {"lang": "config", "index_error": error}}
    change = _file_diff(data, '@@ -3 +3 @@\n-  "a": 1\n+  "a": 2\n')
    assert await _verdict(change, _FileRowsRepo(capped)) == ("no_source_change", [])


def test_a_form_feed_in_a_line_is_no_line_break() -> None:
    """A page break (`\\f`) inside a context line: the diff is split on newlines alone,
    so each hunk's counts match its lines and the change below it is read, by the line
    mapping, the brief's own parse and its read of a deleted file."""
    from server.code.app.symbol.diff import _parse_unified_diff_full

    diff = _file_diff(
        _SHIFT, "@@ -12,3 +12,3 @@\n int a;\f\n x\n-        return 1;\n+        return 2;\n"
    )
    _, _, changes = _parse_unified_diff_full(diff)
    assert [h.removed for h in changes[_SHIFT]] == [((14, 14),)]
    assert rb.parse_diff(diff).deleted == {_SHIFT: [(14, 14)]}
    gone = f"--- a/{_GONE}\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-int a;\f\n-int b;\n"
    assert rb.whole_files(gone) == {_GONE: ["int a;\f", "int b;"]}
    assert rb.whole_files(gone.replace("\n", "\r\n")) == {_GONE: ["int a;\f", "int b;"]}


def test_mapping_many_hunks_onto_many_functions_costs_time_linear_in_both() -> None:
    """A file of n one-line hunks, each in its own one of n functions: the functions that
    hold the changed lines are found once for the file, not once per hunk."""
    from server.code.app.symbol.diff import _parse_unified_diff_full, place_lines
    from tests.unit.code_fixtures import grows_linearly

    def run(n: int) -> None:
        hunks = "".join(f"@@ -{4 * i + 2} +{4 * i + 2} @@\n-a\n+b\n" for i in range(n))
        _, _, changes = _parse_unified_diff_full(_file_diff(_SHIFT, hunks))
        rows = [_fn(f"s{i}", _SHIFT, f"DB::f{i}", 4 * i + 1, 4 * i + 3) for i in range(n)]
        side = {_SHIFT: [(r["start_line"], r["end_line"], r["symbol_id"]) for r in rows]}
        assert place_lines(rows, changes, new_side=side).unmapped == {}

    grows_linearly(run, 1_000, 4_000)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_caller_counts_read_every_tier_id_of_a_definition_and_count_a_site_once() -> None:
    """The compiler's edge and the parser's at one file and line are one call site; a site
    only the parser saw, under the parser's id, counts for the definition, and so does its
    registration caller; a tombstoned edge does not count. Real SQL on clickhouse-local."""
    from server.code.store.index import CodeRepo

    def edge(tier: str, to: str, caller: str, path: str, line: int, gone: str = "NULL") -> str:
        return f"('o', 'n', '{tier}', 'calls', '{to}', '{caller}', '{path}', {line}, " + (
            f"'{caller}', {gone})"
        )

    rows = [
        edge("scip", "s-scip", "DB::FunctionFactory::get", "src/F.cpp", 10),
        edge("treesitter", "s-ts", "DB::FunctionFactory::get", "src/F.cpp", 10),
        edge("treesitter", "s-ts", "DB::registerStorageFoo", "src/S.cpp", 5),
        edge("scip", "s-scip", "DB::Old::caller", "src/O.cpp", 3, "now()"),
        edge("scip", "s-other", "DB::X::y", "src/X.cpp", 1),
    ]
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("code_edges"),
        "INSERT INTO loom.code_edges (org, namespace, tier, edge_kind, to_symbol_id, "
        "from_symbol_id, path, line, from_qualified_name, tombstoned_at) VALUES " + ", ".join(rows),
    )
    counts = await CodeRepo(ch).caller_counts(  # type: ignore[arg-type]
        "o", "n", {"s-scip": "s-scip", "s-ts": "s-scip"}
    )
    assert counts == {"s-scip": {"call_sites": 2, "registration": 1}}


@pytest.mark.asyncio
async def test_serve_applies_tier_sections_and_budget_to_a_stored_payload() -> None:
    payload = await review_brief_build.build_brief(
        _inputs(), call=_Calls(), repo=_Repo(), tracker_rows=_tracker_served, now=_fixed_now
    )
    secs, used, budget = rb.serve(payload, tier="trivial", requested=[])
    assert list(secs) == ["paths", "symbols", "do_not_flag"] and budget == 0
    secs, used, budget = rb.serve(payload, tier="full", requested=[])
    assert list(secs) == list(rb.SECTION_ORDER) and budget == 0
    secs, used, budget = rb.serve(payload, tier="full", requested=["blame"], budget=1)
    assert list(secs) == ["blame"] and secs["blame"]["rows"] == [] and secs["blame"]["truncated"]
    assert secs["blame"]["verdict"] == "candidates" and secs["blame"]["rows_total"] == 2
    # standard never carries blame or qa, whatever is requested
    secs, _, _ = rb.serve(payload, tier="standard", requested=["blame", "qa", "paths"])
    assert list(secs) == ["paths"]


# ---- handler: point read, miss-then-build --------------------------------


class _HandlerRepo:
    def __init__(self, stored: dict[str, Any] | None) -> None:
        self.stored = stored
        self.reads: list[tuple[int, str]] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def review_brief(
        self, org: str, ns: str, *, pr_number: int = 0, merge_sha: str = ""
    ) -> dict[str, Any] | None:
        self.reads.append((pr_number, merge_sha))
        return self.stored

    async def pr_merge_facts(
        self, org: str, ns: str, *, pr_number: int = 0, merge_sha: str = ""
    ) -> dict[str, Any] | None:
        if pr_number != 117354:
            return None
        return {
            "pr_number": 117354,
            "title": "Fix wrong ILIKE results",
            "files": PATHS,
            "merge_sha": SHA.encode("ascii"),
            "merged_at": "2026-09-15 17:05:43",
        }

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted.append((table, rows))


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"repo": None, "built": []}
    monkeypatch.setattr(h, "require_code_intel", lambda: None)
    monkeypatch.setattr(h, "resolve_code_identity", lambda o, n: (ORG, NS))
    monkeypatch.setattr(
        h, "schedule_code_trace", lambda **kw: state.setdefault("traces", []).append(kw)
    )
    monkeypatch.setattr(h, "set_code_span_attributes", lambda **kw: None)
    monkeypatch.setattr(h, "CodeRepo", lambda: state["repo"])
    import server.code.domain.index.repos as repos_mod

    class _Cfg:
        git_dir = "/nonexistent/mirror.git"
        git_branch = "master"
        path_prefixes = ("src/", "tests/")

    monkeypatch.setattr(repos_mod, "repo_for_namespace", lambda o, n: _Cfg())

    async def _no_mirror(*a: Any, **kw: Any) -> None:
        return None  # the mirror fallback is its own test; here the ledger decides

    monkeypatch.setattr(review_brief_sources, "mirror_merge_facts", _no_mirror)
    monkeypatch.setattr(review_brief_sources, "mirror_commit_facts", _no_mirror)

    async def _build_for_merge(repo: Any, org: str, ns: str, **kw: Any) -> dict[str, Any]:
        state["built"].append(kw)
        with degradations.unit():
            payload = await review_brief_build.build_brief(
                rb.BriefInputs(
                    org=org,
                    ns=ns,
                    pr_number=kw["pr_number"],
                    merge_sha=kw["merge_sha"],
                    title=kw["title"],
                    changed_paths=kw["changed_paths"],
                    diff=DIFF,
                    diff_unread=False,
                    parent_sha=PARENT,
                    indexed_commit=SHA,
                    path_prefixes=kw["path_prefixes"],
                ),
                call=state.get("call") or _Calls(),
                repo=_Repo(),
                tracker_rows=state.get("tracker_rows") or _tracker_not_bound,
                now=_fixed_now,
            )
            # the real build's store rule, without its mirror reads
            why = review_brief_build.mark_held_back(payload)
        if not why:
            await repo.insert_rows(
                "code_review_briefs", [review_brief_build.brief_row(org, ns, payload)]
            )
        return payload

    monkeypatch.setattr(review_brief_build, "build_for_merge", _build_for_merge)
    return state


@pytest.mark.asyncio
async def test_miss_builds_once_and_stores_then_the_next_read_is_a_point(
    wired: dict[str, Any],
) -> None:
    repo = _HandlerRepo(stored=None)
    wired["repo"] = repo
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354, tier="full"))
    assert out.source == "built" and out.pr_number == 117354 and out.merge_sha == SHA
    assert wired["built"][0]["merge_sha"] == SHA and wired["built"][0]["path_prefixes"] == (
        "src/",
        "tests/",
    )
    assert wired["built"][0]["changed_paths"] == PATHS
    assert [t for t, _ in repo.inserted] == ["code_review_briefs"]
    assert out.decisions["randomized_setting"] is True and out.token_budget == 0
    gaps = ["uncovered_symbol", "symbol_with_regressions", "randomized_setting"]
    assert out.verdict == "gaps" and out.verdict_causes == gaps
    assert list(out.model_dump())[:2] == ["verdict", "verdict_causes"]
    assert set(out.sections) == set(rb.SERVED_ORDER)
    assert out.tokens_used == sum(section["tokens"] for section in out.sections.values())
    assert not any(section["truncated"] for section in out.sections.values())
    assert wired["traces"][-1]["route"] == "brief_built" and wired["traces"][-1]["abstain"] is False
    # the row it stored is what the next read serves, without a build
    stored_row = repo.inserted[0][1][0]
    repo2 = _HandlerRepo(stored={**stored_row})
    wired["repo"] = repo2
    wired["built"].clear()
    out2 = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354, tier="trivial"))
    assert out2.source == "precomputed" and wired["built"] == [] and repo2.inserted == []
    assert list(out2.sections) == ["paths", "symbols", "do_not_flag"] and out2.token_budget == 0
    # the verdict is the brief's, whatever the tier serves
    assert out2.verdict == "gaps" and out2.verdict_causes == gaps
    assert out2.built_at == "2026-09-15T20:00:00Z" and out2.indexed_commit == SHA
    assert repo2.reads == [(117354, "")]
    # a merge_sha-only read passes the sha through, lower-cased
    await h.handle_code_review_brief(CodeReviewBriefInput(merge_sha=SHA.upper()))
    assert repo2.reads[-1] == (0, SHA)


@pytest.mark.asyncio
async def test_rationale_is_read_on_every_call_and_never_stored(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import code_plane_reads

    reads: list[tuple[str, list[str]]] = []
    diffs: list[int] = []
    rule = "Keep `new_flag` off in the history file: CI randomizes it."

    async def _decisions(org: str, trunk: str, paths: Any, *, limit: int, **kw: Any) -> Any:
        reads.append((trunk, list(paths)))
        row = {
            "memory_key": "design/new-flag",
            "tags": ["decision", "constraint"],
            "pinned": False,
            "code_state": "fresh",
            "line": "- design/new-flag [constraint, decision]: Keep `new_flag` off …",
            "text": rule,
        }
        return code_plane_reads.DecisionRows([row], [])

    async def _diff(org: str, ns: str, payload: Any, **kw: Any) -> tuple[str, bool]:
        diffs.append(kw["pr_number"])
        return DIFF, False

    from server.code.app import memory_links

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: ns)
    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _decisions)
    monkeypatch.setattr(h, "_pr_diff", _diff)
    repo = _HandlerRepo(stored=None)
    wired["repo"] = repo
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354))
    sec = out.sections["rationale"]
    assert sec["verdict"] == "check" and sec["rows"][0]["names"] == ["new_flag"]
    assert out.verdict == "gaps" and out.verdict_causes[-1] == "rationale_check"
    # the stored payload carries no rationale
    assert reads == [(NS, PATHS)] and diffs == [117354]
    stored_row = repo.inserted[0][1][0]
    assert "rationale" not in json.loads(stored_row["payload"])["sections"]
    assert "rationale" not in stored_row["sections"]
    # the next read is a point read that reads the decisions again
    wired["repo"] = _HandlerRepo(stored={**stored_row})
    out2 = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354))
    assert out2.source == "precomputed" and out2.sections["rationale"]["verdict"] == "check"
    assert len(reads) == 2
    # a tier without the section reads nothing for it
    await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354, tier="trivial"))
    await h.handle_code_review_brief(
        CodeReviewBriefInput(pr_number=117354, sections=["paths"], tier="full")
    )
    assert len(reads) == 2


@pytest.mark.asyncio
async def test_rationale_reads_no_diff_when_no_row_names_anything_to_check(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app import memory_links
    from server.memory.app import code_plane_reads

    async def _decisions(org: str, trunk: str, paths: Any, *, limit: int, **kw: Any) -> Any:
        row = {"memory_key": "design/plain", "tags": ["decision"], "pinned": False}
        plain = row | {"code_state": "", "line": "- design/plain: Decided Z.", "text": "Decided Z."}
        return code_plane_reads.DecisionRows([plain], [])

    async def _diff(*a: Any, **kw: Any) -> tuple[str, bool]:
        raise AssertionError("read a diff with nothing to check")

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: ns)
    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _decisions)
    monkeypatch.setattr(h, "_pr_diff", _diff)
    wired["repo"] = _HandlerRepo(stored=None)
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354))
    sec = out.sections["rationale"]
    assert sec["verdict"] == "none" and sec["rows"][0]["memory_key"] == "design/plain"


@pytest.mark.asyncio
async def test_rationale_reads_source_paths_first_and_the_rows_its_settings_allow(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app import memory_links
    from server.memory.app import code_plane_reads
    from server.settings import settings

    calls: list[tuple[list[str], int]] = []

    async def _decisions(org: str, trunk: str, paths: Any, *, limit: int, **kw: Any) -> Any:
        calls.append((list(paths), limit))
        return code_plane_reads.DecisionRows([], [])

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: ns)
    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _decisions)
    monkeypatch.setattr(settings, "code_review_brief_rationale_paths", 1)
    monkeypatch.setattr(settings, "code_review_brief_rationale_rows", 3)
    # a stored brief whose changed paths list the test file first
    test_path, src_path = "tests/queries/0_stateless/03999_x.sql", "src/Core/Settings.cpp"
    paths = [{"path": test_path, "class": "test"}, {"path": src_path, "class": "src"}]
    payload = {
        "v": rb.PAYLOAD_VERSION,
        "pr_number": 117354,
        "merge_sha": SHA,
        "sections": {"paths": rb.section(rb.SERVED, verdict="src", rows=paths)},
    }
    wired["repo"] = _HandlerRepo(stored={"payload": json.dumps(payload)})
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354))
    assert out.source == "precomputed"
    # the source path is read; the test path is the one left out
    assert calls == [([src_path], 3)]
    sec = out.sections["rationale"]
    # a changed path left unread keeps the section from `none` or `clear`
    assert sec["verdict"] == "unknown" and sec["causes"] == ["paths_not_read:1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("budget", "expected_rows"), [(50, 0), (0, 3)])
async def test_rationale_serves_whole_rows_up_to_its_token_setting(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch, budget: int, expected_rows: int
) -> None:
    from server.code.app import memory_links
    from server.memory.app import code_plane_reads
    from server.settings import settings

    rows = [
        {
            "memory_key": f"design/d{i}",
            "tags": ["decision"],
            "pinned": False,
            "code_state": "",
            "line": "- " + "x" * 300,
            "text": "Decided Z.",
        }
        for i in range(3)
    ]

    async def _decisions(org: str, trunk: str, paths: Any, *, limit: int, **kw: Any) -> Any:
        return code_plane_reads.DecisionRows(rows, [])

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: ns)
    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _decisions)
    monkeypatch.setattr(settings, "code_review_brief_rationale_tokens", budget)
    wired["repo"] = _HandlerRepo(stored=None)
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354))
    sec = out.sections["rationale"]
    assert len(sec["rows"]) == expected_rows and sec["rows_total"] == 3
    assert sec["truncated"] is (expected_rows < 3)
    assert not budget or sec["tokens"] <= budget


@pytest.mark.asyncio
async def test_rationale_is_unknown_when_the_trunk_is_refused(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app import memory_links
    from server.memory.app import code_plane_reads

    async def _refused(org: str, trunk: str, paths: Any, *, limit: int, **kw: Any) -> Any:
        return code_plane_reads.DecisionRows([], [], refused=True)

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: ns)
    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _refused)
    wired["repo"] = _HandlerRepo(stored=None)
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354))
    sec = out.sections["rationale"]
    assert sec["verdict"] == "unknown" and sec["causes"] == ["trunk_not_readable"]
    assert sec["rows"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "total", "v", "verdict"),
    [
        # payload version 1 stored impact's list, which stops at its 50 seed files
        (50, 50, 1, "unknown"),
        (49, 49, 1, "clear"),
        # version 2 stores every changed path up to `PATHS_ROWS` and counts them all
        (50, 50, 2, "clear"),
        (50, 300, 2, "unknown"),
    ],
)
async def test_a_stored_path_list_that_may_be_cut_is_never_clear(
    wired: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    stored: int,
    total: int,
    v: int,
    verdict: str,
) -> None:
    from server.code.app import memory_links
    from server.memory.app import code_plane_reads
    from server.settings import settings

    rule = "Keep `distinct_spill_ratio` on by default."
    row = {
        "memory_key": "design/ratio",
        "tags": ["constraint"],
        "pinned": True,
        "code_state": "",
        "line": "- design/ratio [constraint] (pinned): Keep `distinct_spill_ratio` on.",
        "text": rule,
    }

    async def _decisions(org: str, trunk: str, paths: Any, *, limit: int, **kw: Any) -> Any:
        return code_plane_reads.DecisionRows([row], [])

    async def _diff(*a: Any, **kw: Any) -> tuple[str, bool]:
        return DIFF, False  # adds no `distinct_spill_ratio`

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: ns)
    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _decisions)
    monkeypatch.setattr(h, "_pr_diff", _diff)
    monkeypatch.setattr(settings, "code_review_brief_rationale_paths", 50)
    paths = [{"path": f"src/f{i}.cpp", "class": "src"} for i in range(stored)]
    payload = {
        "v": v,
        "pr_number": 117354,
        "merge_sha": SHA,
        "sections": {
            "paths": {**rb.section(rb.SERVED, verdict="src", rows=paths), "rows_total": total}
        },
    }
    wired["repo"] = _HandlerRepo(stored={"payload": json.dumps(payload)})
    # a read that does not store serves an older version's stored brief as it is
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354, store=False))
    assert out.source == "precomputed"
    sec = out.sections["rationale"]
    assert sec["rows"][0]["verdict"] == "clear" and sec["verdict"] == verdict
    assert sec["causes"] == (["paths_maybe_cut"] if verdict == "unknown" else [])


@pytest.mark.asyncio
async def test_rationale_is_unknown_when_no_repository_is_configured(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app import memory_links
    from server.memory.app import code_plane_reads

    async def _decisions(*a: Any, **kw: Any) -> Any:
        raise AssertionError("read decisions with no trunk")

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: "")
    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _decisions)
    wired["repo"] = _HandlerRepo(stored=None)
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354))
    sec = out.sections["rationale"]
    assert sec["verdict"] == "unknown" and sec["causes"] == ["no_repo"] and sec["rows"] == []


@pytest.mark.asyncio
async def test_rationale_is_unknown_when_the_brief_stores_no_changed_path(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app import memory_links
    from server.memory.app import code_plane_reads

    async def _decisions(org: str, trunk: str, paths: Any, *, limit: int, **kw: Any) -> Any:
        assert list(paths) == []
        return code_plane_reads.DecisionRows([], [])

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: ns)
    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _decisions)
    payload = {
        "v": rb.PAYLOAD_VERSION,
        "pr_number": 117354,
        "merge_sha": SHA,
        "sections": {"paths": rb.section(rb.SERVED, verdict="no_paths", rows=[])},
    }
    wired["repo"] = _HandlerRepo(stored={"payload": json.dumps(payload)})
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354))
    sec = out.sections["rationale"]
    assert sec["verdict"] == "unknown" and sec["causes"] == ["no_paths"]


@pytest.mark.asyncio
async def test_rationale_fails_open_to_a_failed_section(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import code_plane_reads

    async def _boom(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("down")

    from server.code.app import memory_links

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: ns)
    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _boom)
    wired["repo"] = _HandlerRepo(stored=None)
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=117354))
    assert out.sections["rationale"]["status"] == rb.FAILED
    assert out.sections["rationale"]["causes"] == ["decisions_for_paths:RuntimeError"]
    assert out.sections["paths"]["status"] == rb.SERVED


@pytest.mark.asyncio
async def test_unknown_pr_is_missing_not_an_error(wired: dict[str, Any]) -> None:
    repo = _HandlerRepo(stored=None)
    wired["repo"] = repo
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=1))
    assert out.source == "missing" and out.sections == {} and out.decisions == {}
    assert repo.inserted == [] and wired["built"] == []
    assert wired["traces"][-1]["abstain"] is True and wired["traces"][-1]["verdict"] == "no_brief"


class _LedgerUnreadCalls(_Calls):
    """A sub-op that answers but notes the merge ledger it could not read."""

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "code.symbol_history":
            degradations.partial("code_index", "merge_ledger_unread", RuntimeError("down"))
        return await super().__call__(op, body)


class _NewSideUnreadCalls(_Calls):
    """An impact whose read of the new side failed, which it reports as a cause only."""

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        out = await super().__call__(op, body)
        if op == "code.impact":
            out = {**out, "causes": [*(out.get("causes") or []), "new_side_failed"]}
        return out


async def _tracker_unavailable(
    org: str, ns: str, pr: int, syms: list[dict[str, Any]]
) -> tuple[str, list[dict[str, Any]]]:
    from server.tracker.domain.errors import TrackerUnavailable

    raise TrackerUnavailable("tracker down")


def _fail_blame(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    wired["call"] = _Calls(fail={"code.blame_range"})


def _note_ledger_unread(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    wired["call"] = _LedgerUnreadCalls()


def _new_side_unread(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    wired["call"] = _NewSideUnreadCalls()


def _tracker_down(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    wired["tracker_rows"] = _tracker_unavailable


def _trunk_unread(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app import memory_links

    def _raise(org: str, ns: str) -> str:
        raise RuntimeError("trunk unread")

    monkeypatch.setattr(memory_links, "trunk_namespace", _raise)


def _rationale_without_mirror(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """A decision names a setting to check, and this host has no mirror to read the diff
    from."""
    from server.code.app import memory_links
    from server.code.app.index import mirrors
    from server.memory.app import code_plane_reads

    async def _decisions(org: str, trunk: str, paths: Any, **kw: Any) -> Any:
        row = {
            "memory_key": "design/new-flag",
            "tags": ["decision", "constraint"],
            "pinned": False,
            "code_state": "fresh",
            "line": "- design/new-flag [constraint, decision]: Keep `new_flag` off …",
            "text": "Keep `new_flag` off in the history file: CI randomizes it.",
        }
        return code_plane_reads.DecisionRows([row], [])

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: ns)
    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _decisions)

    async def _history_dir(cfg: Any, **kw: Any) -> tuple[str, str]:
        assert kw == {"clone": False}  # a brief read never starts a clone
        return "", "no_git_mirror: not cloned on this host"

    monkeypatch.setattr(mirrors, "_present", lambda cfg: False)
    monkeypatch.setattr(h, "history_dir", _history_dir)


def _diff_unread(out: CodeReviewBriefOutput, body: dict[str, Any]) -> bool:
    return out.sections["rationale"]["verdict"] == "unknown" and any(
        d.startswith("git_mirror: diff_unread") for d in body["degraded"]
    )


def _cap_coverage(wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_brief_build, "MAX_COVERAGE_SYMBOLS", 1)


def _capped(out: CodeReviewBriefOutput, body: dict[str, Any]) -> bool:
    return "not_claimed:1" in out.sections["tests"]["causes"]


def _new_side_failed(out: CodeReviewBriefOutput, body: dict[str, Any]) -> bool:
    # listed nowhere else, so this case reaches `complete` through the held-back brief alone
    return out.sections["symbols"]["failed"] == ["code.impact:new_side_failed"] and (
        "degraded" not in body
    )


def _truncated(out: CodeReviewBriefOutput, body: dict[str, Any]) -> bool:
    return any(section["truncated"] for section in out.sections.values())


_PR = {"pr_number": 117354}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "inp", "complete", "shows"),
    [
        pytest.param(None, _PR, True, None, id="clean"),
        pytest.param(_fail_blame, _PR, False, None, id="section_raised"),
        pytest.param(_note_ledger_unread, _PR, False, None, id="sub_op_note"),
        pytest.param(_tracker_down, _PR, False, None, id="tracker_unavailable"),
        pytest.param(_new_side_unread, _PR, False, _new_side_failed, id="failed_without_note"),
        pytest.param(
            _new_side_unread, {**_PR, "sections": ["paths"]}, False, None, id="failed_unserved"
        ),
        pytest.param(_trunk_unread, _PR, False, None, id="rationale_unread"),
        pytest.param(_rationale_without_mirror, _PR, False, _diff_unread, id="diff_no_mirror"),
        pytest.param(_cap_coverage, _PR, True, _capped, id="caps_only"),
        pytest.param(None, {**_PR, "token_budget": 50}, True, _truncated, id="token_cut"),
        pytest.param(None, {"pr_number": 1}, False, None, id="missing"),
    ],
)
async def test_complete_is_true_only_when_a_brief_is_served_with_nothing_degraded(
    wired: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    setup: Any,
    inp: dict[str, Any],
    complete: bool,
    shows: Any,
) -> None:
    """A cap or a token cut is a limit, not a fallback; any degraded note, and no brief,
    is not complete."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.arg_check import response_body

    wired["repo"] = _HandlerRepo(stored=None)
    if setup is not None:
        setup(wired, monkeypatch)
    degradations.begin()
    out = await h.handle_code_review_brief(CodeReviewBriefInput(**inp))
    body = response_body(OPERATIONS_BY_NAME["code.review_brief"], {}, out)
    assert out.complete is complete and body["complete"] is complete
    if complete:
        assert "degraded" not in body and not rb.failed_reads(out.sections)
    if shows is not None:
        assert shows(out, body)


def test_input_validates_names_and_the_key_rule_is_the_handlers() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        CodeReviewBriefInput(pr_number=1, sections=["impact"])
    with pytest.raises(ValidationError):
        CodeReviewBriefInput(pr_number=1, tier="deep")
    with pytest.raises(ValidationError):
        CodeReviewBriefInput(merge_sha="not-a-sha")
    assert CodeReviewBriefInput(pr_number=1).tier == "standard"
    # a keyless body parses: the namespace gate must answer a refused
    # principal before any shape complaint (integration leak suite posts
    # pr_number=0 and no merge_sha at every code read op)
    assert CodeReviewBriefInput(pr_number=0).merge_sha == ""


@pytest.mark.asyncio
async def test_keyless_request_is_a_validation_error_after_the_gate(wired: dict[str, Any]) -> None:
    from server.core.errors import ValidationError

    repo = _HandlerRepo(stored=None)
    wired["repo"] = repo
    with pytest.raises(ValidationError):
        await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=0))
    assert repo.reads == [] and repo.inserted == [] and wired["built"] == []


# ---- ingest: the brief rides the pack's trigger ---------------------------


async def _ingest_one_commit(
    monkeypatch: pytest.MonkeyPatch, build_brief: Any, result: Any, **kw: Any
) -> tuple[int | None, list[str]]:
    """One commit of one changed file whose subject names a PR, through `_ingest_commit`:
    what it returned and the tables its repository was asked to insert into."""
    from types import SimpleNamespace as NS_

    import server.code.app.index.ingest_pass as ci
    from server.code.app.index import pass_commit as ingest_commit
    from server.code.store.index import build_row

    monkeypatch.setattr(ci.settings, "code_ingest_dependents_enabled", False)
    monkeypatch.setattr(ci.settings, "code_closure_repair_enabled", False)
    monkeypatch.setattr(ci.settings, "code_ingest_max_files_per_commit", 100)
    monkeypatch.setattr(ci.settings, "code_chunk_max_chars", 3000)

    class _Git:
        async def diff_files(self, git_dir: str, base: str, head: str) -> list[Any]:
            return [NS_(status="M", path="src/a.cpp")]

        async def show_file(self, git_dir: str, sha: str, path: str, max_bytes: int = 0) -> bytes:
            return b"int f() { return 1; }"

        async def commit_subject(self, git_dir: str, sha: str) -> str:
            return "Fix a thing (#117354)"

    stats = NS_(
        excluded=False,
        skipped=False,
        error="",
        chunks_new=1,
        chunks_kept=0,
        embedded=0,
        embed_stubs=0,
        symbols_new=1,
        edges_new=0,
        described=0,
        symbol_summaries=[],
    )

    async def ingest_file(*a: Any, **k: Any) -> Any:
        return stats

    async def build_pack(*a: Any, **k: Any) -> str:
        return "# pack"

    class _Repo2:
        def __init__(self) -> None:
            self.tables: list[str] = []

        async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
            self.tables.append(table)

    repo = _Repo2()
    landed = await ingest_commit._ingest_commit(
        repo,
        ORG,
        NS,
        "/mirror.git",
        PARENT,
        SHA,
        embedder=NS_(model_name="m"),
        llm=None,
        describe=False,
        prefixes=("src/",),
        result=result,
        build_pack=build_pack,
        estimate_tokens=lambda t: 1,
        build_row=build_row,
        gitrepo=_Git(),
        ingest_file=ingest_file,
        tombstone_file=None,
        build_brief=build_brief,
        **kw,
    )
    return landed, repo.tables


@pytest.mark.asyncio
async def test_ingest_builds_the_brief_after_the_pack_and_a_failure_is_not_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import pass_budget as ingest_budget

    built: list[dict[str, Any]] = []

    async def build_brief(repo: Any, org: str, ns: str, **kw: Any) -> None:
        built.append(kw)
        if kw["pr_number"] == 117354 and len(built) == 2:
            raise RuntimeError("brief down")

    result = ingest_budget.CodeIngestResult()
    for _ in range(2):
        _, tables = await _ingest_one_commit(monkeypatch, build_brief, result)
        assert tables == ["code_context_packs"]  # the brief's insert is the builder's
    assert result.packs_built == 2 and result.briefs_built == 1 and result.briefs_failed == 1
    assert built[0]["pr_number"] == 117354 and built[0]["merge_sha"] == SHA
    assert built[0]["parent_sha"] == PARENT and built[0]["changed_paths"] == ["src/a.cpp"]
    assert built[0]["title"] == "Fix a thing (#117354)" and built[0]["git_dir"] == "/mirror.git"
    # the rows of the PR's files are at the merge this step wrote, not yet at `git_head`
    assert built[0]["rows_at"] == SHA


class _DeadlineClock:
    """A pass clock with `left` seconds to its deadline; every round may start."""

    def __init__(self, left: float) -> None:
        self.left = left

    def can_start(self, files: int) -> bool:
        return True

    def observe(self, files: int, seconds: float) -> None:
        pass

    def seconds_left(self) -> float:
        return self.left


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cap", "clock"),
    [(60.0, _DeadlineClock(0.05)), (0.05, None), (0.05, _DeadlineClock(3600.0))],
)
async def test_a_brief_that_never_returns_is_cut_and_the_commit_lands(
    monkeypatch: pytest.MonkeyPatch, cap: float, clock: Any
) -> None:
    """A brief past the pass deadline, or past the bound of one brief, is cut: the commit
    lands with its pack, the brief counts as failed and is built on its first read."""
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index import pass_commit as ingest_commit

    monkeypatch.setattr(ingest_commit, "_BRIEF_SECONDS", cap)

    async def build_brief(repo: Any, org: str, ns: str, **kw: Any) -> None:
        await asyncio.Event().wait()

    result = ingest_budget.CodeIngestResult()
    landed, tables = await asyncio.wait_for(
        _ingest_one_commit(monkeypatch, build_brief, result, clock=clock), 5
    )
    assert landed is None and tables == ["code_context_packs"]
    assert (result.packs_built, result.briefs_built, result.briefs_failed) == (1, 0, 1)


@pytest.mark.asyncio
async def test_a_brief_at_the_pass_deadline_is_not_started_and_its_reads_stop_when_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no time left the brief is a miss, built on its first read; one that runs sends
    its reads with `readonly = 2`, so ClickHouse stops what a cut leaves running."""
    from server.code.app.index import pass_budget as ingest_budget
    from server.core import ch

    readonly: list[Any] = []

    async def build_brief(repo: Any, org: str, ns: str, **kw: Any) -> None:
        readonly.append(ch.statement_settings("SELECT 1").get("readonly"))

    late = ingest_budget.CodeIngestResult()
    _, tables = await _ingest_one_commit(monkeypatch, build_brief, late, clock=_DeadlineClock(0.0))
    assert readonly == [] and tables == ["code_context_packs"]
    assert (late.packs_built, late.briefs_built, late.briefs_failed) == (1, 0, 1)
    await _ingest_one_commit(monkeypatch, build_brief, ingest_budget.CodeIngestResult())
    assert readonly == [2]


@pytest.mark.asyncio
async def test_brief_builder_reads_through_the_handler_op_seam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The service holds no handler imports: the worker hands it the handler-owned seam."""
    from types import SimpleNamespace as NS_

    from server.code.app.index import pass_stream as ingest_stream

    seen: dict[str, Any] = {}

    async def _build_for_merge(repo: Any, org: str, ns: str, **kw: Any) -> dict[str, Any]:
        seen.update(kw)
        return {}

    monkeypatch.setattr(review_brief_build, "build_for_merge", _build_for_merge)
    build = ingest_stream._brief_builder(NS_(path_prefixes=("src/",)))
    await build(object(), ORG, NS, pr_number=1)
    assert seen["call"] is h.call_code_op and seen["path_prefixes"] == ("src/",)


def test_review_brief_builder_imports_no_handler_or_operation() -> None:
    import ast
    import inspect

    names: list[str] = []
    for mod in (rb, review_brief_build, review_brief_sources):
        tree = ast.parse(inspect.getsource(mod))
        names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        names += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not [
        m
        for m in names
        if m.startswith(("server.code.app.review_brief", "server.code.api", "server.operations"))
    ]


class _FailingRepo(_Repo):
    """`_Repo` whose `failing` read raises; the merge ledger has no row."""

    def __init__(self, failing: str) -> None:
        super().__init__()
        self.failing = failing

    def _check(self, read: str) -> None:
        if read == self.failing:
            raise TimeoutError

    async def functions_for_paths(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
        self._check("functions_for_paths")
        return await super().functions_for_paths(*a, **kw)

    async def caller_counts(self, *a: Any) -> dict[str, dict[str, int]]:
        self._check("caller_counts")
        return await super().caller_counts(*a)

    async def symbol_stats(self, *a: Any) -> dict[str, dict[str, Any]]:
        self._check("symbol_stats")
        return await super().symbol_stats(*a)

    async def get_state(self, org: str, ns: str, key: str) -> str:
        if key != "git_head":
            self._check("fit")
        return await super().get_state(org, ns, key)

    async def pr_merge_facts(self, *a: Any, **kw: Any) -> dict[str, Any]:
        self._check("pr_merge_facts")
        return {}


def _merge_reads(monkeypatch: pytest.MonkeyPatch, tracker: Any) -> None:
    """The mirror's parent and diff, the tracker section's reader, and the stored row as
    its payload."""
    from server.code.app.index import gitrepo, packs

    async def run(git_dir: str, *args: str) -> str:
        return PARENT if args[0] == "rev-parse" else DIFF

    monkeypatch.setattr(gitrepo, "run", run)
    monkeypatch.setattr(packs, "tracker_section_rows", tracker)
    monkeypatch.setattr(review_brief_build, "brief_row", lambda org, ns, payload: payload)


@pytest.mark.asyncio
async def test_a_brief_whose_impact_read_failed_has_a_failed_history_not_no_symbols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no impact read the touched definitions are unknown: the history section is
    failed and names the read, where a PR that touches no function is `no_symbols`."""
    from server.observability import degradations

    _merge_reads(monkeypatch, _tracker_not_bound)
    with degradations.unit():
        payload = await review_brief_build.build_for_merge(
            _FailingRepo("code.impact"),
            ORG,
            NS,
            git_dir="/x",
            pr_number=117354,
            title="t",
            merge_sha=SHA,
            changed_paths=PATHS,
            call=_Calls(fail={"code.impact"}),
            history_before="2026-09-01T12:00:00Z",
        )
    hist = payload["sections"]["history"]
    assert (hist["status"], hist["verdict"]) == ("failed", "unknown")
    assert hist["failed"] == ["code.impact:RuntimeError"]
    assert hist["before"] == "2026-09-01T12:00:00Z"


@pytest.mark.parametrize(
    ("failing", "cause", "status"),
    [
        # the PR's diff: impact places no line, so no function is touched
        ("diff", "git_diff:OSError", "failed"),
        # the merge's first parent the diff is taken from
        ("rev-parse", "git_rev_parse:OSError", "failed"),
        # the drift read: a line may have been placed on another definition
        ("--literal-pathspecs", "git_diff:OSError", "served"),
        # the caller counts and fan-in the touched functions are ranked by: the history
        # may read another six of them
        ("caller_counts", "caller_counts:TimeoutError", "served"),
        ("symbol_stats", "fan_in:TimeoutError", "served"),
    ],
)
@pytest.mark.asyncio
async def test_a_brief_whose_diff_or_drift_read_failed_has_a_failed_history(
    monkeypatch: pytest.MonkeyPatch, failing: str, cause: str, status: str
) -> None:
    """The touched definitions rest on the PR's diff, the drift read and the reads they
    are ranked by as on the impact read: when one failed the history names it in
    `failed`, so a grade leaves the PR out rather than scoring a short record."""
    from server.code.app.index import gitrepo
    from server.observability import degradations

    _merge_reads(monkeypatch, _tracker_not_bound)

    async def run(git_dir: str, *args: str) -> str:
        if args[0] == failing:
            raise OSError("git down")
        return PARENT if args[0] == "rev-parse" else DIFF

    monkeypatch.setattr(gitrepo, "run", run)
    calls = _Calls()

    async def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
        out = await calls(op, body)
        return {**out, "touched_symbols": []} if op == "code.impact" and not body["diff"] else out

    with degradations.unit():
        payload = await review_brief_build.build_for_merge(
            _FailingRepo(failing),
            ORG,
            NS,
            git_dir="/x",
            pr_number=117354,
            title="t",
            merge_sha=SHA,
            changed_paths=PATHS,
            call=call,
            rows_at=PARENT,
            history_before="2026-09-01T12:00:00Z",
        )
    hist = payload["sections"]["history"]
    assert hist["status"] == status and cause in hist["failed"]
    assert hist["before"] == "2026-09-01T12:00:00Z"
    assert payload["stored"] is False


@pytest.mark.parametrize(
    ("failing", "note"),
    [
        ("code.impact", "code.review_brief: symbols_failed (RuntimeError)"),
        ("functions_for_paths", "code_index: function_rows_unread (TimeoutError)"),
        ("caller_counts", "code_index: caller_counts_unread (TimeoutError)"),
        ("symbol_stats", "code_index: fan_in_unread (TimeoutError)"),
        ("code.coverage_claim", "code.review_brief: coverage_claim_failed (RuntimeError)"),
        ("code.test_home", "code.review_brief: test_home_failed (RuntimeError)"),
        ("code.test_gate", "code.review_brief: test_gate_failed (RuntimeError)"),
        ("code.setting_facts", "code.review_brief: setting_facts_failed (RuntimeError)"),
        ("code.symbol_history", "code.review_brief: symbol_history_failed (RuntimeError)"),
        ("code.blame_range", "code.review_brief: blame_range_failed (RuntimeError)"),
        ("tracker", "code.review_brief: tracker_failed (TimeoutError)"),
        ("fit", "code.review_brief: risk_failed (TimeoutError)"),
        ("pr_merge_facts", "code_index: pr_author_unread (TimeoutError)"),
    ],
)
@pytest.mark.asyncio
async def test_a_merged_brief_whose_read_failed_names_it_and_is_served_unstored(
    monkeypatch: pytest.MonkeyPatch, failing: str, note: str
) -> None:
    from server.observability import degradations

    async def tracker(*a: Any) -> tuple[str, list[dict[str, Any]]]:
        if failing == "tracker":
            raise TimeoutError
        return await _tracker_not_bound(*a)

    _merge_reads(monkeypatch, tracker)
    repo = _FailingRepo(failing)
    with degradations.unit():
        payload = await review_brief_build.build_for_merge(
            repo,
            ORG,
            NS,
            git_dir="/x",
            pr_number=117354,
            title="t",
            merge_sha=SHA,
            changed_paths=PATHS,
            call=_Calls(fail={failing}),
        )
        assert degradations.current() == [note]
    assert payload["stored"] is False and repo.inserted == []


@pytest.mark.asyncio
async def test_a_mirror_built_brief_whose_tracker_read_failed_names_it_and_is_served_unstored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its provenance is read before the build: stored, every later read would serve
    `tracker: failed` without the note."""
    from server.observability import degradations

    async def down(*a: Any) -> Any:
        raise TimeoutError

    _merge_reads(monkeypatch, _tracker_not_bound)
    monkeypatch.setattr(review_brief_sources, "tracker_pr_facts", down)
    repo = _FailingRepo("")
    with degradations.unit():
        facts: dict[str, Any] = {"pr_number": 117354, "title": "t"}
        provenance = await review_brief_sources.mirror_provenance(ORG, NS, facts)
        payload = await review_brief_build.build_for_merge(
            repo,
            ORG,
            NS,
            git_dir="/x",
            pr_number=117354,
            title="t",
            merge_sha=SHA,
            changed_paths=PATHS,
            call=_Calls(),
            provenance=provenance,
        )
        assert degradations.current() == ["code.review_brief: reviewers_unread (TimeoutError)"]
    assert payload["provenance"]["tracker"] == rb.FAILED
    assert payload["stored"] is False and repo.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bound", "read", "closed"),
    [
        ("open", "", False),
        ("restricted", "", True),  # the record's tracker side raised: the binding decides
        ("unclassified", "", True),
        ("open", "restricted", True),  # the binding moved off the tracker the record read
        ("restricted", "open", True),
        ("open", "open", False),
    ],
)
async def test_history_rows_name_no_pr_a_restricted_tracker_read(
    monkeypatch: pytest.MonkeyPatch, bound: str, read: str, closed: bool
) -> None:
    """A stored brief is read by every viewer of the code namespace, so a record that may
    rest on a restricted tracker (or one whose classification is unread), the bound one
    or the one the record says it read, names no PR in it, as that tracker stays out of
    its `qa` section."""
    import server.identity.app.namespace_classification as nc
    import server.tracker.app.binding as binding_mod
    from server.auth.directory import ClassificationUnavailable

    async def is_restricted(org: str, ns: str) -> bool:
        if ns == "unclassified":
            raise ClassificationUnavailable("directory unread")
        return ns == "restricted"

    async def refresh() -> None:
        return None

    monkeypatch.setattr(nc, "is_restricted", is_restricted)
    monkeypatch.setattr(binding_mod, "refresh_overrides", refresh)
    monkeypatch.setattr(binding_mod, "tracker_namespace_for", lambda org, ns: bound)
    evidence = [
        {"pr_number": 3, "kinds": ["fix", "caused_issue"], "caused_issues": [9]},
        {"pr_number": 2, "kinds": ["revert"]},
    ]

    async def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
        return {
            "verdict": "history",
            "symbol": {"path": "app/counter.py"},
            "summary": {"named_fix_prs": 1, "reverts": 1, "caused_issues": [9]},
            "regression_prs": evidence,
            "tracker_namespace": read,
        }

    hist = await review_brief_build._history_section(
        call, _inputs(), [("app.counter::bump", "app/counter.py")]
    )
    # the counts and the verdict stand either way
    assert hist["verdict"] == "regressions" and hist["rows"][0]["named_fix_prs"] == 1
    if closed:
        # a tracker match or link may be all a fix entry rests on: none is copied
        assert "regression_prs" not in hist["rows"][0]
    else:
        assert hist["rows"][0]["regression_prs"] == evidence
    # an unread classification keeps the brief unstored, deciding no verdict
    unread = "unclassified" in (bound, read)
    assert rb.failed_reads({"history": hist}) == (
        ["history:tracker_classification_unread"] if unread else []
    )
    assert hist["causes"] == []


@pytest.mark.asyncio
async def test_a_record_of_another_file_reads_no_tracker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A record whose symbol is another file's is discarded, so its tracker does not keep
    the brief unstored."""
    import server.identity.app.namespace_classification as nc
    import server.tracker.app.binding as binding_mod
    from server.auth.directory import ClassificationUnavailable

    async def is_restricted(org: str, ns: str) -> bool:
        raise ClassificationUnavailable("directory unread")

    async def refresh() -> None:
        return None

    monkeypatch.setattr(nc, "is_restricted", is_restricted)
    monkeypatch.setattr(binding_mod, "refresh_overrides", refresh)
    monkeypatch.setattr(binding_mod, "tracker_namespace_for", lambda org, ns: "qa")

    async def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
        return {
            "verdict": "history",
            "symbol": {"path": "app/other.py"},
            "summary": {"named_fix_prs": 1},
            "regression_prs": [{"pr_number": 3, "kinds": ["fix"]}],
            "tracker_namespace": "qa",
        }

    hist = await review_brief_build._history_section(
        call, _inputs(), [("app.counter::bump", "app/counter.py")]
    )
    assert hist["rows"][0]["verdict"] == "unknown"
    assert "regression_prs" not in hist["rows"][0]
    assert rb.failed_reads({"history": hist}) == []


def test_a_one_line_definition_both_tiers_name_by_one_id_has_a_known_extent() -> None:
    from server.code.store.index.symbol_rank import _prefer_scip

    def fn(tier: str) -> dict[str, Any]:
        return {
            "symbol_id": "x",
            "qualified_name": "app::reset",
            "name": "reset",
            "path": "app/jobs.cc",
            "start_line": 12,
            "end_line": 12,
            "tier": tier,
            "kind": "function",
            "extent_commit": "c",
        }

    rows = _prefer_scip([fn("treesitter"), fn("scip")])
    touched = {"path": "app/jobs.cc", "qualified_name": "app::reset", "start_line": 12}
    assert review_brief_build._definition_row(touched, review_brief_build._by_key(rows)) == rows[0]
    assert (
        review_brief_build._definition_row(touched, review_brief_build._by_key([fn("scip")]))
        is None
    )


def test_a_compiler_line_outside_the_body_of_one_id_leaves_the_parser_row() -> None:
    """Read without revisions, the tiers' rows of one id meet across commits: lines added
    or removed above the function since the compiler ran leave its line outside the
    parser's span, so the parser row stands and the brief reads its extent, not a one-line
    definition."""
    from server.code.store.index.symbol_rank import _prefer_scip

    def fn(tier: str, start: int, end: int) -> dict[str, Any]:
        return {
            "symbol_id": "x",
            "qualified_name": "app::reset",
            "name": "reset",
            "path": "app/jobs.cc",
            "start_line": start,
            "end_line": end,
            "tier": tier,
            "kind": "function",
        }

    (kept,) = _prefer_scip([fn("treesitter", 43, 73), fn("scip", 40, 40)])
    assert (kept["tier"], kept["start_line"], kept["end_line"]) == ("treesitter", 43, 73)
    touched = {"path": "app/jobs.cc", "qualified_name": "app::reset", "start_line": 43}
    assert review_brief_build._definition_row(touched, review_brief_build._by_key([kept])) == kept
    # lines removed above it: the compiler's line now lies below the parser's span
    (kept,) = _prefer_scip([fn("scip", 80, 80), fn("treesitter", 43, 73)])
    assert (kept["tier"], kept["start_line"], kept["end_line"]) == ("treesitter", 43, 73)


def test_a_brief_cut_inside_trailing_context_leaves_the_file_whole() -> None:
    # the old lines a hunk shows are no change: a cut past the last changed line is none
    diff = "--- a/m.py\n+++ b/m.py\n@@ -1,3 +1,3 @@\n-a\n+b\n c\n d\n"
    assert review_brief_build.cut_paths(diff, diff) == set()
    assert review_brief_build.cut_paths(diff, diff[:-2]) == set()
    assert review_brief_build.cut_paths(diff, diff[: diff.index("+b")]) == {"m.py"}
