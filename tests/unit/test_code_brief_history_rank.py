"""The review brief's history section is ordered by what the PR changed. First: a
regression PR that last touched the lines the PR deletes or replaces. Last: a hub's record,
whose fixes are mostly its callers' (`review_brief_build._rank_history`)."""

from __future__ import annotations

from typing import Any

from server.code.app.index import review_brief_build
from server.settings import settings


def _row(name: str, path: str, prs: list[int], *, caused: int = 0) -> dict[str, Any]:
    return {
        "qualified_name": name,
        "path": path,
        "caused_issues": caused,
        "regression_prs": [{"pr_number": n, "title": f"Fix {n}"} for n in prs],
    }


def _blame(path: str, blamed: dict[int, int]) -> dict[str, Any]:
    candidates = [{"pr_number": n, "lines_blamed": lines} for n, lines in blamed.items()]
    return {"rows": [{"path": path, "candidates": candidates}]}


def test_a_regression_pr_that_last_touched_the_replaced_lines_ranks_first():
    hub = _row("DB::Exception::Exception", "src/Common/Exception.cpp", [11, 12])
    masking = _row("DB::mask", "src/Parsers/mask.cpp", [21, 22, 23])
    history = {"rows": [hub, masking]}
    review_brief_build._rank_history(
        history, _blame("src/Parsers/mask.cpp", {23: 5}), {(hub["qualified_name"], hub["path"])}
    )
    first, last = history["rows"]
    assert first["qualified_name"] == "DB::mask"
    assert [pr["pr_number"] for pr in first["regression_prs"]] == [23, 21, 22]
    assert first["regression_prs"][0]["lines_blamed"] == 5
    assert "lines_blamed" not in first["regression_prs"][1]
    assert last["hub"] is True and "hub" not in first


def test_a_row_with_a_blamed_pr_moves_ahead_of_a_row_the_counts_put_first():
    counted = _row("DB::f", "src/f.cpp", [31, 32], caused=1)
    blamed = _row("DB::g", "src/g.cpp", [41])
    history = {"rows": [counted, blamed]}
    review_brief_build._rank_history(history, _blame("src/g.cpp", {41: 2}), set())
    assert [r["qualified_name"] for r in history["rows"]] == ["DB::g", "DB::f"]


def test_a_hub_that_shares_a_blamed_line_keeps_its_place():
    hub = _row("DB::Exception::Exception", "src/Common/Exception.cpp", [11])
    other = _row("DB::f", "src/f.cpp", [31])
    history = {"rows": [hub, other]}
    blame = {
        "rows": [
            {
                "path": "src/Common/Exception.cpp",
                "candidates": [{"pr_number": 11, "lines_blamed": 1}],
            },
            {"path": "src/f.cpp", "candidates": [{"pr_number": 31, "lines_blamed": 3}]},
        ]
    }
    review_brief_build._rank_history(history, blame, {(hub["qualified_name"], hub["path"])})
    assert [r["qualified_name"] for r in history["rows"]] == ["DB::Exception::Exception", "DB::f"]


def test_lines_blamed_sums_the_files_ranges():
    row = _row("DB::f", "src/f.cpp", [31])
    blame = {
        "rows": [
            {"path": "src/f.cpp", "candidates": [{"pr_number": 31, "lines_blamed": 2}]},
            {"path": "src/f.cpp", "candidates": [{"pr_number": 31, "lines_blamed": 3}]},
        ]
    }
    review_brief_build._rank_history({"rows": [row]}, blame, set())
    assert row["regression_prs"][0]["lines_blamed"] == 5


def test_a_candidate_that_blames_no_line_ranks_nothing():
    row = _row("DB::f", "src/f.cpp", [31, 32])
    history = {"rows": [row]}
    review_brief_build._rank_history(history, _blame("src/f.cpp", {32: 0}), set())
    assert [pr["pr_number"] for pr in row["regression_prs"]] == [31, 32]
    assert not any("lines_blamed" in pr for pr in row["regression_prs"])


def test_a_hub_that_traces_an_issue_keeps_its_place():
    hub = _row("DB::Exception::Exception", "src/Common/Exception.cpp", [11], caused=1)
    other = _row("DB::f", "src/f.cpp", [31])
    history = {"rows": [hub, other]}
    review_brief_build._rank_history(history, {}, {(hub["qualified_name"], hub["path"])})
    assert [r["qualified_name"] for r in history["rows"]] == ["DB::Exception::Exception", "DB::f"]
    assert history["rows"][0]["hub"] is True


def test_a_quiet_hub_goes_after_the_other_rows():
    hub = _row("DB::Exception::Exception", "src/Common/Exception.cpp", [11])
    other = _row("DB::f", "src/f.cpp", [])
    history = {"rows": [hub, other]}
    review_brief_build._rank_history(history, {}, {(hub["qualified_name"], hub["path"])})
    assert [r["qualified_name"] for r in history["rows"]] == ["DB::f", "DB::Exception::Exception"]


def test_blame_in_another_file_does_not_rank_a_pr():
    row = _row("DB::f", "src/f.cpp", [31, 32])
    history = {"rows": [row]}
    review_brief_build._rank_history(history, _blame("src/g.cpp", {32: 4}), set())
    assert [pr["pr_number"] for pr in row["regression_prs"]] == [31, 32]
    assert not any("lines_blamed" in pr for pr in row["regression_prs"])


def test_a_hub_is_a_definition_at_the_fan_in_threshold(monkeypatch):
    monkeypatch.setattr(settings, "code_symbol_uses_hub_fan_in", 200)
    rows = [
        {"qualified_name": "a", "path": "a.cpp", "fan_in_nontest": 200},
        {"qualified_name": "b", "path": "b.cpp", "fan_in_nontest": 199},
    ]
    assert review_brief_build._hubs(rows) == {("a", "a.cpp")}
    # one overload is called from 20 sites, the name from thousands
    overload = {"qualified_name": "c", "path": "c.cpp", "fan_in_nontest": 20, "fan_in_name": 9000}
    assert review_brief_build._hubs([overload]) == {("c", "c.cpp")}
    # called from its tests alone: not a hub
    tested = {"qualified_name": "d", "path": "d.cpp", "fan_in": 9000, "fan_in_nontest": 0}
    assert review_brief_build._hubs([tested]) == set()
    monkeypatch.setattr(settings, "code_symbol_uses_hub_fan_in", 0)
    assert review_brief_build._hubs(rows) == set()


def test_a_failed_section_is_left_as_it_is():
    history: dict[str, Any] = {"verdict": "unknown"}
    review_brief_build._rank_history(history, {"verdict": "unknown"}, set())
    assert history == {"verdict": "unknown"}
