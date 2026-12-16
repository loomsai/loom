"""code.symbol_history: the timeline is loom's file-level PR
record narrowed by QA's diff text to the function, with linked issues,
reverts, review comments inside the span, what the PRs caused and the open
issues naming the function; every count a floor; QA absent = file-level
and said so."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

import server.code.app.symbol as cs
import server.code.app.symbol_history as h
import server.tracker.app.binding as binding
from server.code.api.models_history import CodeSymbolHistoryInput
from server.code.app.index import review_brief_build
from server.code.app.index.review_brief import BriefInputs
from server.code.domain.index import symbol_history as sh
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.tracker.domain.errors import TrackerUnavailable

ORG, NS, QA = "clickhouse", "code-clickhouse", "tracker-clickhouse"
REPO = "ClickHouse/ClickHouse"
PATH = "src/Storages/MergeTree/MergeTreeData.cpp"
SEED = {
    "qualified_name": "DB::MergeTreeData::loadDataParts",
    "path": PATH,
    "start_line": 1200,
    "end_line": 1400,
    "tier": "scip",
    "symbol_id": "s1",
}
PRS = [
    {
        "pr_number": 900,
        "title": "Fix crash in parts loading",
        "author": "a",
        "merged_at": datetime(2026, 9, 1),
        "linked_issues": [100],
        "is_revert": False,
        "files": [PATH, "tests/test_parts_loading.py"],
    },
    {
        "pr_number": 850,
        "title": 'Revert "Parallel parts loading"',
        "author": "b",
        "merged_at": datetime(2026, 8, 1),
        "linked_issues": [],
        "is_revert": True,
        "files": [PATH],
    },
    {
        "pr_number": 800,
        "title": "Rename a variable",
        "author": "robot-ch",
        "merged_at": datetime(2026, 7, 1),
        "linked_issues": [],
        "is_revert": False,
        "files": [PATH],
    },
    {
        "pr_number": 700,
        "title": "Parallel parts loading",
        "author": "c",
        "merged_at": datetime(2026, 6, 1),
        "linked_issues": [],
        "is_revert": False,
        "files": [PATH],
        "body_excerpt": "Makes loadDataParts run in a thread pool.",
    },
]
COMMENTS = [
    {
        "pr_number": 900,
        "line": 1250,
        "author": "rev",
        "body": "x" * 60,
        "comment_created_at": datetime(2026, 9, 1),
    },
    {
        "pr_number": 700,
        "line": 20,
        "author": "rev",
        "body": "y" * 60,
        "comment_created_at": datetime(2026, 6, 1),
    },
]


# ---- pure helpers -------------------------------------------------------------


def test_in_span_and_fix_title() -> None:
    assert (
        sh.in_span(1250, 1200, 1400)
        and sh.in_span(1198, 1200, 1400)
        and not sh.in_span(20, 1200, 1400)
    )
    assert not sh.in_span(0, 1200, 1400)
    assert sh.is_fix_title("Fix crash in parts loading", []) and sh.is_fix_title("Refactor", [100])
    assert not sh.is_fix_title("Refactor", [])


def test_build_rows_marks_touch_from_tracker_and_summarises() -> None:
    tracker_facts = {
        900: {
            "repo": REPO,
            "matched_symbols": ["loadDataParts"],
            "has_test": 1,
            "ci_result": "success",
            "minor_version": "26.9",
        },
        800: {"repo": REPO, "matched_symbols": [], "has_test": None},
        700: {"repo": REPO, "matched_symbols": ["loadDataParts"], "has_test": 0},
    }
    edges = [
        {
            "src_ref": f"{REPO}#700",
            "rel_type": "caused_by",
            "dst_ref": f"{REPO}#100",
            "direction": "in",
        },
        {
            "src_ref": f"{REPO}#900",
            "rel_type": "fixes",
            "dst_ref": f"{REPO}#101",
            "direction": "out",
        },
    ]
    rows = sh.build_rows(
        PRS,
        issue_facts={100: {"title": "Crash on restart", "state": "closed"}},
        comments=COMMENTS,
        span=(1200, 1400),
        tracker_facts=tracker_facts,
        tracker_edges=edges,
        frames=["loadDataParts"],
    )
    by = {r.pr_number: r for r in rows}
    assert [r.pr_number for r in rows] == [900, 850, 800, 700]
    assert (
        by[900].touches_symbol == "true"
        and by[900].tracker["has_test"] is True
        and by[900].tracker["first_release"] == "26.9"
    )
    assert by[900].comments_on_symbol == 1 and by[900].is_fix
    assert [i["number"] for i in by[900].linked_issues] == [100, 101] and by[900].linked_issues[0][
        "title"
    ] == "Crash on restart"
    assert (
        by[800].touches_symbol == "false" and by[850].touches_symbol == "unknown"
    )  # no QA row for 850
    assert by[900].comments_on_symbol == 1
    assert by[700].tracker["caused"] == [100] and by[700].touches_symbol == "true"
    summary = sh.summarize(rows, window_prs=60, open_issues=2, qa_ok=True)
    assert summary["prs_total"] == 3 and summary["fix_prs"] == 1 and summary["reverts"] == 1
    assert (
        summary["named_prs"] == 2 and summary["named_fix_prs"] == 1
    )  # 900 (QA + comment), 700 (QA)
    assert summary["caused_issues"] == [100] and summary["authors"] == ["a", "b", "c"]
    assert summary["note"].startswith(
        "3 PRs touched this function in the 60-PR window (2026-06-01 → 2026-09-01); "
        "2 have a diff naming it or a review comment inside the function (1 fix); 1 were fixes;"
        " 1 revert"
    )
    assert "2 open issues name it today" in summary["note"]


def _evidence(rows: list[sh.PrRow], **kw: Any) -> list[dict[str, Any]]:
    return sh.regression_prs(rows, org="acme", namespace="code-shop", **kw)


def test_regression_prs_name_the_rows_behind_the_counts_strongest_first() -> None:
    def row(n: int, title: str, at: str, **kw: Any) -> sh.PrRow:
        return sh.PrRow(pr_number=n, title=title, merged_at=f"{at}T10:00:00", **kw)

    rows = [
        # a named fix counted only for closing an issue, newest
        row(60, "Speed up the loader", "2026-09-05", is_fix=True, touches_symbol="named"),
        # a fix whose diff misses the function adds to no count
        row(50, "Fix crash", "2026-09-04", is_fix=True, touches_symbol="false"),
        row(
            40,
            "Fix crash in load_items",
            "2026-09-03",
            is_fix=True,
            touches_symbol="true",
            files=["app/items.py", "tests/fixtures/items.json", "tests/test_items.py"],
        ),
        row(30, 'Revert "Load items"', "2026-09-02", is_revert=True, is_fix=True),
        row(20, "Load items in parallel", "2026-09-01", tracker={"caused": [100, 101]}),
        # a fix that also caused an issue backs two counts: strongest
        row(
            10,
            "Fix race",
            "2026-08-01",
            is_fix=True,
            touches_symbol="true",
            tracker={"caused": [102]},
        ),
    ]
    out = _evidence(rows)
    assert [e["pr_number"] for e in out] == [10, 40, 30]
    assert out[0]["kinds"] == ["fix", "caused_issue"] and out[0]["caused_issues"] == [102]
    assert out[0]["fix_by"] == "title" and "test_gate" not in out[0]
    assert out[0]["merged_at"] == "2026-08-01"
    # the runnable test before its fixture, as code.test_gate arguments in this namespace
    assert out[1]["test_gate"] == {
        "org": "acme",
        "namespace": "code-shop",
        "files": ["tests/test_items.py", "tests/fixtures/items.json"],
    }
    assert out[2]["kinds"] == ["revert"] and "fix_by" not in out[2]
    # past the cap: the PR issues trace back to before a fix counted only for an issue
    rest = _evidence([r for r in rows if r.pr_number in (60, 20)])
    assert [(e["pr_number"], e.get("fix_by")) for e in rest] == [(20, None), (60, "linked_issue")]
    assert rest[0]["caused_issues"] == [100, 101]
    # more counts first: a fix counted only for an issue that also caused one leads
    both = sh.PrRow(
        pr_number=5,
        title="Speed up the loader",
        merged_at="2026-01-01T00:00:00",
        is_fix=True,
        touches_symbol="named",
        tracker={"caused": [103]},
    )
    lead = _evidence([both, *[r for r in rows if r.pr_number in (40, 30)]])
    assert [(e["pr_number"], e.get("fix_by")) for e in lead] == [
        (5, "linked_issue"),
        (40, "title"),
        (30, None),
    ]
    # the entries and the counts come from one rule
    summary = sh.summarize(rows, window_prs=10, open_issues=0, qa_ok=True)
    assert summary["named_fix_prs"] == 3 and summary["reverts"] == 1
    assert summary["caused_issues"] == [100, 101, 102]


def test_regression_test_files_follow_the_deployments_run_recipes() -> None:
    # a layout no built-in recipe knows: ledger order until a run template names the cases
    row = sh.PrRow(
        pr_number=7,
        title="Fix overflow in tally",
        merged_at="2026-09-01T00:00:00",
        is_fix=True,
        touches_symbol="true",
        files=["spec/tally.expected", "spec/tally.case"],
    )
    plain = _evidence([row])
    assert plain[0]["test_gate"]["files"] == ["spec/tally.expected", "spec/tally.case"]
    recipes = '[{"pattern": "^spec/.+\\\\.case$", "run": "./run-case {path}"}]'
    ordered = _evidence([row], run_templates=recipes)
    assert ordered[0]["test_gate"]["files"] == ["spec/tally.case", "spec/tally.expected"]


def test_regression_prs_keep_four_test_files_runnable_first() -> None:
    fixtures = [f"tests/fixtures/case{i}.json" for i in range(4)]
    row = sh.PrRow(
        pr_number=8,
        title="Fix leak in pool",
        merged_at="2026-09-01T00:00:00",
        is_fix=True,
        touches_symbol="true",
        files=[*fixtures, "tests/test_pool.py", "tests/test_pool_reuse.py"],
    )
    out = _evidence([row])[0]
    assert out["test_gate"]["files"] == [
        "tests/test_pool.py",
        "tests/test_pool_reuse.py",
        "tests/fixtures/case0.json",
        "tests/fixtures/case1.json",
    ]


def test_a_layout_without_a_run_recipe_keeps_its_named_tests_before_fixtures() -> None:
    # a C++ and a Java layout no built-in recipe runs: the file named as a test survives the cap
    def fix(n: int, files: list[str]) -> sh.PrRow:
        return sh.PrRow(
            pr_number=n,
            title="Fix overflow",
            merged_at=f"2026-09-0{n}T00:00:00",
            is_fix=True,
            touches_symbol="true",
            files=files,
        )

    data = [f"lib/tests/data/{c}.txt" for c in "abcd"]
    java = [f"core/src/test/fixtures/{c}.json" for c in "abcd"]
    out = _evidence(
        [
            fix(2, [*data, "lib/tests/gtest_counter.cpp"]),
            fix(1, [*java, "core/src/test/java/app/CounterTest.java"]),
        ]
    )
    assert out[0]["test_gate"]["files"][0] == "lib/tests/gtest_counter.cpp"
    assert out[1]["test_gate"]["files"][0] == "core/src/test/java/app/CounterTest.java"
    assert all(len(e["test_gate"]["files"]) == 4 for e in out)


def test_regression_prs_break_ties_on_the_newest_and_match_the_counts() -> None:
    def row(n: int, at: str, touch: str) -> sh.PrRow:
        return sh.PrRow(
            pr_number=n, title="Fix leak", merged_at=at, is_fix=True, touches_symbol=touch
        )

    rows = [
        row(1, "2026-07-01T00:00:00", "true"),
        row(2, "2026-09-01T00:00:00", "named"),
        # a fix that touched only the file is no named fix: neither counted nor named
        row(3, "2026-10-01T00:00:00", "unknown"),
    ]
    assert [e["pr_number"] for e in _evidence(rows)] == [2, 1]
    summary = sh.summarize(rows, window_prs=10, open_issues=0, qa_ok=True)
    assert summary["named_fix_prs"] == 2 and summary["fix_prs"] == 3


def test_build_rows_keep_the_files_a_pr_changed() -> None:
    rows = sh.build_rows(
        [{"pr_number": 1, "title": "t", "files": ["app/items.py", "tests/test_items.py"]}],
        issue_facts={},
        comments=[],
        span=(1, 2),
        tracker_facts={},
        tracker_edges=[],
        frames=[],
    )
    assert rows[0].files == ["app/items.py", "tests/test_items.py"]


def test_without_tracker_rows_stay_file_level_and_the_note_says_so() -> None:
    rows = sh.build_rows(
        PRS,
        issue_facts={},
        comments=[],
        span=(1200, 1400),
        tracker_facts={},
        tracker_edges=[],
        frames=["loadDataParts"],
    )
    by = {r.pr_number: r for r in rows}
    # 700's description names the function: text is no evidence the function changed
    assert by[700].touches_symbol == "unknown" and by[900].touches_symbol == "unknown"
    summary = sh.summarize(rows, window_prs=60, open_issues=0, qa_ok=False)
    assert summary["prs_total"] == 4 and summary["named_prs"] == 0
    assert "its file" in summary["note"] and "tracker record unavailable" in summary["note"]
    assert sh.verdict_of([], resolved=False) == ("unknown", ["symbol_unresolved"])
    assert sh.verdict_of([], resolved=True) == ("no_history", [])


# ---- handler -----------------------------------------------------------------


class _Repo:
    """The ledger reads, `before` applied as the store's SQL applies it."""

    async def pr_history_for(self, org, ns, *, paths=None, symbol_names=None, limit=5, before=None):
        assert paths == [PATH]
        return [p for p in PRS if before is None or p["merged_at"] < before]

    async def review_comments_for(
        self, org, ns, paths, *, exclude_pr=0, limit=30, humans_only=True, before=None
    ):
        if before is None:
            return COMMENTS
        merged = {p["pr_number"] for p in PRS if p["merged_at"] < before}
        return [
            c for c in COMMENTS if c["comment_created_at"] < before and c["pr_number"] in merged
        ]

    opened: dict[int, datetime] = {}  # issue -> opened_at, for the `before` reads

    async def items_by_number(self, org, ns, numbers, *, within_head=True):
        if not within_head:
            return {n: {"opened_at": self.opened[n]} for n in numbers if n in self.opened}
        return {100: {"title": "Crash on restart", "state": "closed", "is_pr": 0}}


class _Source:
    def __init__(self, *, down=False, edges=()) -> None:
        self.down = down
        self.edges = list(edges)

    async def prs_facts(self, org, ns, numbers, *, names=None):
        if self.down:
            raise TrackerUnavailable("OPEN")
        return {
            900: {
                "repo": REPO,
                "matched_symbols": list(names or []),
                "has_test": 1,
                "ci_result": "success",
                "minor_version": "26.9",
            }
        }

    async def open_issues_naming(self, org, ns, tokens, *, limit=5):
        return [
            {
                "number": 300,
                "title": "loadDataParts slow",
                "severity_level": "medium",
                "primary_component": "MergeTree",
            }
        ]

    async def edges_from(self, org, ns, refs, rels=None):
        return list(self.edges)


@pytest.fixture
def wired(monkeypatch):
    monkeypatch.setattr(h, "CodeRepo", lambda: _Repo())
    monkeypatch.setattr(h, "require_code_intel", lambda: None)
    monkeypatch.setattr(h, "schedule_code_trace", lambda **kw: None)
    state: dict[str, Any] = {"seeds": [SEED], "src": _Source(), "qa": QA}

    async def _resolve(repo, org, ns, *, symbol_id, name):
        return list(state["seeds"])

    monkeypatch.setattr(cs, "_resolve_symbols", _resolve)

    async def _authorized(org, code_ns, *, hides_answer=True):
        return state["qa"]

    monkeypatch.setattr(binding, "authorized_tracker_namespace", _authorized)
    import server.tracker.store.source as qs

    monkeypatch.setattr(qs, "TrackerSource", lambda org, ns: state["src"])
    return state


def test_op_is_registered_experimental_viewer_read() -> None:
    op = OPERATIONS_BY_NAME["code.symbol_history"]
    assert op.required_role == Role.VIEWER and op.maturity == "experimental" and op.idempotent
    # the "name or symbol_id" rule is not the model's
    assert CodeSymbolHistoryInput(org=ORG, namespace=NS).name == ""


@pytest.mark.asyncio
async def test_missing_subject_is_refused_in_the_handler_after_the_gate(wired) -> None:
    """The "name or symbol_id" rule lives in the handler, after the namespace
    gate (as the review brief, backport gap and first build ops do), so a refused principal
    never learns the op's argument shape from a model-level 422."""
    from server.core.errors import ValidationError

    with pytest.raises(ValidationError, match="name or symbol_id is required"):
        await h.handle_code_symbol_history(CodeSymbolHistoryInput(org=ORG, namespace=NS))
    with pytest.raises(ValidationError):
        await h.handle_code_symbol_history(CodeSymbolHistoryInput(org=ORG, namespace=NS, name="  "))


@pytest.mark.asyncio
async def test_handler_assembles_loom_and_tracker(wired) -> None:
    out = await h.handle_code_symbol_history(
        CodeSymbolHistoryInput(
            org=ORG, namespace=NS, name="DB::MergeTreeData::loadDataParts", limit=3
        )
    )
    assert (
        out.verdict == "history"
        and out.causes == []
        and out.tracker_namespace == QA
        and not out.tracker_unavailable
    )
    assert out.symbol["path"] == PATH and out.symbol["start_line"] == 1200
    assert [p["pr_number"] for p in out.prs] == [900, 850, 800]
    assert out.prs[0]["touches_symbol"] == "true" and out.prs[0]["qa"]["has_test"] is True
    assert out.prs[0]["linked_issues"][0] == {
        "number": 100,
        "title": "Crash on restart",
        "state": "closed",
    }
    assert out.review_comments == [
        {
            "pr_number": 900,
            "line": 1250,
            "author": "rev",
            "excerpt": "x" * 60,
            "at": "2026-09-01T00:00:00",
        }
    ]
    assert out.open_issues_naming[0]["number"] == 300 and out.summary["open_issues_naming"] == 1
    assert out.summary["reverts"] == 1 and out.summary["last_touched"] == "2026-09-01"
    assert [(e["pr_number"], e["kinds"]) for e in out.regression_prs] == [
        (900, ["fix"]),
        (850, ["revert"]),
    ]
    # replayable on the namespace the history was read from
    assert out.regression_prs[0]["test_gate"] == {
        "org": ORG,
        "namespace": NS,
        "files": ["tests/test_parts_loading.py"],
    }
    # the evidence reads the whole window, not the `limit` rows served
    one = await h.handle_code_symbol_history(
        CodeSymbolHistoryInput(
            org=ORG, namespace=NS, name="DB::MergeTreeData::loadDataParts", limit=1
        )
    )
    assert len(one.prs) == 1 and one.regression_prs == out.regression_prs


@pytest.mark.asyncio
async def test_before_reads_the_record_as_it_stood_then(wired, monkeypatch) -> None:
    """With `before`, the PRs merged and the comments left before it, a PR's fixes, the
    issues traced to a PR that the items sync has opened before it, and no open issues: they
    are today's. The tracker's own edge time is a backfill's, after every bound, and is not
    read."""
    from server.core.errors import ValidationError
    from server.observability import degradations

    def caused(issue: int, repo: str = REPO) -> dict[str, Any]:
        return {
            "src_ref": f"{REPO}#900",
            "dst_ref": f"{repo}#{issue}",
            "rel_type": "caused_by",
            "direction": "in",
            "observed_at": datetime(2026, 12, 1),
        }

    # the items sync lacks 503; 504 is another repository's issue, so the items sync's 504
    # is not it
    monkeypatch.setattr(
        _Repo,
        "opened",
        {501: datetime(2026, 9, 10), 502: datetime(2026, 9, 20), 504: datetime(2026, 1, 1)},
    )
    fixes = {
        "src_ref": f"{REPO}#800",
        "dst_ref": f"{REPO}#555",
        "rel_type": "fixes",
        "direction": "out",
        "observed_at": datetime(2026, 12, 1),
    }
    edges = [caused(501), caused(502), caused(503), caused(504, "other/repo"), fixes]
    wired["src"] = _Source(edges=edges)
    name = "DB::MergeTreeData::loadDataParts"

    now = await h.handle_code_symbol_history(
        CodeSymbolHistoryInput(org=ORG, namespace=NS, name=name)
    )
    assert now.before == "" and now.summary["caused_issues"] == [501, 502, 503, 504]
    assert now.summary["open_issues_naming"] == 1

    then = await h.handle_code_symbol_history(
        CodeSymbolHistoryInput(
            org=ORG, namespace=NS, name=name, before="2026-09-15T02:00:00.5+02:00"
        )
    )
    # echoed as the SQL applies it: UTC, whole seconds
    assert then.before == "2026-09-15T00:00:00Z"
    assert then.summary["caused_issues"] == [501]
    assert then.open_issues_naming == [] and then.summary["open_issues_naming"] == 0
    assert [p["pr_number"] for p in then.prs] == [900, 850, 800, 700]
    # the tracker's fixes edge makes the PR a fix in the record as it stood then
    renamed = next(p for p in then.prs if p["pr_number"] == 800)
    assert renamed["is_fix"] and [i["number"] for i in renamed["linked_issues"]] == [555]

    earlier = await h.handle_code_symbol_history(
        CodeSymbolHistoryInput(org=ORG, namespace=NS, name=name, before="2026-08-15")
    )
    assert [p["pr_number"] for p in earlier.prs] == [850, 800, 700]
    assert earlier.review_comments == [] and earlier.summary["caused_issues"] == []
    assert [e["pr_number"] for e in earlier.regression_prs] == [850]

    linked_facts = _Repo.items_by_number

    async def _unread(self, org, ns, numbers, *, within_head=True):
        if not within_head:
            raise TimeoutError
        return await linked_facts(self, org, ns, numbers)

    # issue times that cannot be read drop the traced issues alone, and say so; the linked
    # issues and the tracker's fixes stay
    monkeypatch.setattr(_Repo, "items_by_number", _unread)
    with degradations.scoped():
        unread = await h.handle_code_symbol_history(
            CodeSymbolHistoryInput(org=ORG, namespace=NS, name=name, before="2026-09-15")
        )
        notes = degradations.current()
    assert unread.summary["caused_issues"] == [] and "issue_times_unread" in unread.causes
    assert not any("issue_facts_unread" in n for n in notes)
    by_pr = {p["pr_number"]: p for p in unread.prs}
    assert by_pr[900]["linked_issues"][0]["title"] == "Crash on restart"
    assert by_pr[800]["is_fix"] and [i["number"] for i in by_pr[800]["linked_issues"]] == [555]
    assert unread.tracker_namespace == QA and not unread.tracker_unavailable
    assert unread.prs[0]["qa"]["has_test"] is True
    assert "code_index: issue_times_unread (TimeoutError)" in notes

    for bad in ("soon", "1960-01-01"):
        with pytest.raises(ValidationError) as ei:
            await h.handle_code_symbol_history(
                CodeSymbolHistoryInput(org=ORG, namespace=NS, name=name, before=bad)
            )
        assert ei.value.to_detail()["code"] == "BAD_TIME"


@pytest.mark.asyncio
async def test_before_is_whole_seconds_in_every_filter() -> None:
    """The SQL bind truncates `{before:DateTime}` to whole seconds; the issue-time filter
    reads the same bound, so an issue opened at the bound's second is out, as a PR merged
    then is."""
    before = h._before_of("2026-09-15T00:00:00.5Z")
    assert before == datetime(2026, 9, 15) and h._before_of("") is None

    class Items:
        async def items_by_number(self, org, ns, numbers, *, within_head=True):
            return {7: {"opened_at": datetime(2026, 9, 15)}}

    edge = {"src_ref": "o/r#1", "dst_ref": "o/r#7", "rel_type": "caused_by", "direction": "in"}
    kept, ok = await h._links_before(Items(), ORG, NS, [edge], before)  # type: ignore[arg-type]
    assert (kept, ok) == ([], True)


@pytest.mark.asyncio
async def test_unbound_unavailable_and_unresolved(wired) -> None:
    wired["qa"] = ""
    out = await h.handle_code_symbol_history(
        CodeSymbolHistoryInput(org=ORG, namespace=NS, name="x")
    )
    assert out.verdict == "history" and out.tracker_namespace == "" and not out.tracker_unavailable
    assert {p["touches_symbol"] for p in out.prs} == {
        "unknown",
        "named",
    } and out.open_issues_naming == []
    from server.observability import degradations

    wired["qa"], wired["src"] = QA, _Source(down=True)
    with degradations.unit():
        out = await h.handle_code_symbol_history(
            CodeSymbolHistoryInput(org=ORG, namespace=NS, name="x")
        )
        assert degradations.current() == ["tracker: symbol_facts_unread (TrackerUnavailable)"]
    assert (
        out.tracker_unavailable
        and out.causes == ["tracker_unavailable"]
        and out.summary["prs_total"] == 4
        and out.tracker_namespace == QA
    )
    wired["seeds"] = []
    out = await h.handle_code_symbol_history(
        CodeSymbolHistoryInput(org=ORG, namespace=NS, name="nope")
    )
    assert out.verdict == "unknown" and out.causes == ["symbol_unresolved"] and out.prs == []


@pytest.mark.asyncio
async def test_a_name_with_several_definitions_answers_ambiguous(wired) -> None:
    """Picking the first definition would attach another function's PRs to the answer."""
    other = {**SEED, "qualified_name": "DB::Other::" + "loadDataParts", "path": "src/Other.cpp"}
    wired["seeds"] = [SEED, other]
    out = await h.handle_code_symbol_history(
        CodeSymbolHistoryInput(org=ORG, namespace=NS, name="loadDataParts")
    )
    assert out.ambiguous is True and out.verdict == "unknown"
    assert out.causes == ["symbol_ambiguous"] and out.prs == []
    assert out.candidates == [SEED["qualified_name"], other["qualified_name"]]


@pytest.mark.asyncio
async def test_two_rows_of_one_definition_are_not_ambiguous(wired) -> None:
    wired["seeds"] = [SEED, {**SEED, "tier": "treesitter"}]
    out = await h.handle_code_symbol_history(
        CodeSymbolHistoryInput(org=ORG, namespace=NS, name="loadDataParts")
    )
    assert out.ambiguous is False


@pytest.mark.asyncio
async def test_a_tracker_side_or_issue_read_that_raised_is_named(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A side that raised names no namespace, and is unavailable all the same."""
    from server.observability import degradations

    class _Broken(_Source):
        async def prs_facts(self, org, ns, numbers, *, names=None):
            raise RuntimeError("boom")

    async def _no_items(self, org, ns, numbers):
        raise TimeoutError

    wired["src"] = _Broken()
    monkeypatch.setattr(_Repo, "items_by_number", _no_items)
    with degradations.unit():
        out = await h.handle_code_symbol_history(
            CodeSymbolHistoryInput(org=ORG, namespace=NS, name="x")
        )
        notes = degradations.current()
    assert out.tracker_unavailable and out.causes == ["tracker_unavailable"]
    assert out.tracker_namespace == "" and out.prs[0]["linked_issues"] == [{"number": 100}]
    assert notes == [
        "code_index: issue_facts_unread (TimeoutError)",
        "tracker: symbol_facts_unread (RuntimeError)",
    ]


@pytest.mark.asyncio
async def test_handler_orders_test_files_by_the_deployments_run_templates(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the ledger lists the fixture first; only the deployment's template runs the case
    monkeypatch.setitem(PRS[0], "files", [PATH, "spec/parts.expected", "spec/parts.case"])
    recipes = '[{"pattern": "^spec/.+[.]case$", "run": "./run-case {path}"}]'
    monkeypatch.setattr(h.settings, "code_test_gate_run_templates", recipes)
    out = await h.handle_code_symbol_history(
        CodeSymbolHistoryInput(org=ORG, namespace=NS, name="DB::MergeTreeData::loadDataParts")
    )
    assert out.regression_prs[0]["test_gate"]["files"] == ["spec/parts.case", "spec/parts.expected"]


def test_one_suites_files_do_not_crowd_out_another_suite() -> None:
    suite_a = [f"spec/alpha/{c}.case" for c in "abcd"]
    row = sh.PrRow(
        pr_number=4,
        title="Fix reconnect",
        merged_at="2026-09-01T00:00:00",
        is_fix=True,
        touches_symbol="true",
        files=[*suite_a, "spec/beta/a.case"],
    )
    recipes = '[{"pattern": "^spec/([^/]+)/", "run": "./run-suite {g1}"}]'
    files = _evidence([row], run_templates=recipes)[0]["test_gate"]["files"]
    assert files[:2] == [suite_a[0], "spec/beta/a.case"]
    assert len(files) == 4


def test_a_template_that_does_not_format_counts_as_no_recipe() -> None:
    row = sh.PrRow(
        pr_number=9,
        title="Fix overflow",
        merged_at="2026-09-01T00:00:00",
        is_fix=True,
        touches_symbol="true",
        files=["spec/a.case"],
    )
    for run in ("./run {path", "./run {path.x}", "./run {path[x]}"):
        recipes = json.dumps([{"pattern": "^spec/", "run": run}])
        assert _evidence([row], run_templates=recipes)[0]["test_gate"]["files"] == ["spec/a.case"]


@pytest.mark.asyncio
async def test_without_a_tracker_record_only_a_review_comment_names_the_function() -> None:
    """A fix whose title holds the function's name, inside a longer identifier, as
    another scope's class, or bare, is no named fix: without the tracker's record of a
    PR's diff only a review comment inside the span says the PR touched the function, so
    title matches make no `regressions`. That holds with no tracker bound, and with one
    bound for a PR it holds no record of."""
    prs = [
        {"pr_number": 21433, "title": "Fix ParsingException::displayText()"},
        {"pr_number": 14050, "title": "Fix extra info for Poco::Exception"},
        {"pr_number": 900, "title": "Fix crash in loadDataParts"},
        {"pr_number": 950, "title": "Fix Exception message"},
    ]
    for qa_ok, notes in ((False, "a review comment"), (True, "a diff naming it or a review")):
        rows = sh.build_rows(
            prs,
            issue_facts={},
            comments=[{"pr_number": 900, "line": 1250}],
            span=(1200, 1400),
            # the tracker holds a record of 950 only, whose diff does not name the function
            tracker_facts={950: {"matched_symbols": []}} if qa_ok else {},
            tracker_edges=[],
            frames=["Exception"],
        )
        by = {r.pr_number: r.touches_symbol for r in rows}
        recorded = "false" if qa_ok else "unknown"
        assert by == {21433: "unknown", 14050: "unknown", 900: "named", 950: recorded}
        summary = sh.summarize(rows, window_prs=10, open_issues=0, qa_ok=qa_ok)
        assert summary["named_fix_prs"] == 1
        assert f"1 has {notes}" in summary["note"]
        assert [e["pr_number"] for e in _evidence(rows)] == [900]

    # fix titles alone are fixes of the file, which decide nothing in a review brief
    titles_only = sh.build_rows(
        prs[:2],
        issue_facts={},
        comments=[],
        span=(1200, 1400),
        tracker_facts={},
        tracker_edges=[],
        frames=["Exception"],
    )
    counts = sh.summarize(titles_only, window_prs=10, open_issues=0, qa_ok=False)

    path = "src/Common/Exception.cpp"

    async def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
        assert op == "code.symbol_history"
        return {"verdict": "history", "symbol": {"path": path}, "summary": counts}

    inputs = BriefInputs(
        org=ORG,
        ns=NS,
        pr_number=1,
        merge_sha="m",
        title="t",
        changed_paths=[],
        diff="",
        diff_unread=False,
    )
    defs = [("DB::Exception::Exception", path)]
    hist = await review_brief_build._history_section(call, inputs, defs)
    assert hist["verdict"] == "file_fixes"
