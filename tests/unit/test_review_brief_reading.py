"""code.review_brief with `order: "reading"`: the served symbol rows as steps in call order
with the PR's test files last, each step with the decisions the rationale's one read found
on its file and the conventions one `code.conventions` call found there. A read that fails
or runs long leaves the steps served with its cause; a read without the order, or one that
serves no symbols section, is answered as before."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

import server.code.app.review_brief as h
import server.code.app.review_brief_reading as reading
from server.code.api.models_review import CodeReviewBriefInput
from server.code.app.index import review_brief as rb
from server.code.domain.index import conventions as cv
from server.code.domain.index import conventions_rules as cr
from server.core import ch, ttl_cache
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.arg_check import response_body
from tests.unit.clock_fake import ManualClock

ORG, NS = "acme", "code-widgets"
OP = OPERATIONS_BY_NAME["code.review_brief"]
# what every `code.conventions` call asks: the rules that can show a break
ASKED = {"org": ORG, "namespace": NS, "rules": list(cr.BREAK_RULES)}


def _symbol(name: str, path: str, line: int, **kw: Any) -> dict[str, Any]:
    row = {"qualified_name": name, "path": path, "start_line": line, "tier": "treesitter"}
    return row | {"callers_hop1": 1, "fan_in": 0, "fan_in_nontest": 0, **kw}


def _payload(symbols: list[dict[str, Any]], **over: Any) -> dict[str, Any]:
    paths = [{"path": p, "class": "src"} for p in sorted({s["path"] for s in symbols})]
    paths.append({"path": "tests/test_a.py", "class": "test"})
    return {
        "v": rb.PAYLOAD_VERSION,
        "pr_number": 7,
        "merge_sha": "ab" * 20,
        "built_at": "2026-01-01T00:00:00Z",
        "sections": {
            "paths": rb.section(rb.SERVED, verdict="src", rows=paths),
            "symbols": rb.section(rb.SERVED, verdict="touched", rows=symbols),
        },
        **over,
    }


# stored in impact's order, not in call order
MERGED = _payload(
    [_symbol("c", "src/c.py", 3), _symbol("a", "src/a.py", 1), _symbol("b", "src/b.py", 2)]
)
FUNCTIONS = [
    {"symbol_id": f"id-{n}", "qualified_name": n, "path": f"src/{n}.py", "start_line": line}
    | {"end_line": line + 5, "tier": "treesitter", "kind": "function"}
    for n, line in (("a", 1), ("b", 2), ("c", 3), ("n", 1))
]


class _Repo:
    def __init__(self, payload: dict[str, Any], edges: list[tuple[str, str]]) -> None:
        self.payload = payload
        self.edges = edges
        self.edges_raise: Exception | None = None
        self.functions_raise: Exception | None = None
        self.reads: list[tuple[str, list[str]]] = []

    async def review_brief(self, org: str, ns: str, **kw: Any) -> dict[str, Any]:
        return {"payload": json.dumps(self.payload)}

    async def functions_for_paths(
        self, org: str, ns: str, paths: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        self.reads.append(("functions_for_paths", list(paths)))
        if self.functions_raise is not None:
            raise self.functions_raise
        return [dict(f) for f in FUNCTIONS if f["path"] in paths]

    async def call_edges_among(
        self, org: str, ns: str, ids: list[str], *, limit: int
    ) -> list[dict[str, str]]:
        self.reads.append(("call_edges_among", sorted(ids)))
        if self.edges_raise is not None:
            raise self.edges_raise
        return [
            {"from_symbol_id": f, "to_symbol_id": t} for f, t in self.edges if {f, t} <= set(ids)
        ][:limit]


def _decision(key: str, found_on: list[str], *, constraint: bool = False) -> dict[str, Any]:
    tags = ["decision", "constraint"] if constraint else ["decision"]
    return {
        "memory_key": key,
        "tags": tags,
        "pinned": False,
        "code_state": "",
        "line": f"- {key} [{', '.join(tags)}]: Keep it simple.",
        "text": "Keep it simple.",
        "found_on": found_on,
    }


def _wide(name: str, line: int) -> cr.TouchedFunction:
    dirs = {"src/x", "src/y", "src/z"}
    return cr.TouchedFunction(
        f"id-{name}", name, name, f"src/{name}.py", line, line, caller_dirs=dirs
    )


# what `code.conventions` answers, from its rules
RULES = [
    r.as_dict()
    for r in (
        # both widely called, `a` named by a test and `c` not: the rule is violated on `c`
        cr.rule_wide_callers_untested(
            [_wide("a", 1), _wide("c", 3)],
            {"id-a": ("covered_by", 2), "id-c": ("uncovered", 0)},
            min_dirs=2,
            control_ok=True,
        ),
        # the category is rare under `src`, the prefix the PR touches most; `tests` is listed
        # beside it
        cr.rule_changelog_category(
            "documentation",
            "label:pr-documentation",
            {"src": {"bug_fix": 40}, "tests": {"bug_fix": 3}},
        ),
        cr.rule_bugfix_has_test(
            ["src/b.py", "tests/queries/0_stateless/01_b.sql"], {}, "Fix b", ["pr-bugfix"], ""
        ),
        cr.rule_test_only_change(["src/b.py", "tests/test_a.py"]),
    )
]


def _unknown(rule: str) -> dict[str, Any]:
    return cv.RuleResult(rule, verdict=cv.UNKNOWN).as_dict()


# the lead's row: `documentation` is rare under `src`
LEAD = {
    "rule": "changelog_category",
    "verdict": "unusual",
    "line": "documentation is 0.0% of the 40 merged PRs under src, most bug_fix",
}


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from server.code.app import memory_links
    from server.memory.app import code_plane_reads

    state: dict[str, Any] = {
        "repo": _Repo(MERGED, [("id-a", "id-b"), ("id-b", "id-c")]),
        "decision_reads": [],
        "conventions": [],
        "contexts": [],
    }
    monkeypatch.setattr(h, "require_code_intel", lambda: None)
    monkeypatch.setattr(h, "resolve_code_identity", lambda o, n: (ORG, NS))
    monkeypatch.setattr(h, "schedule_code_trace", lambda **kw: None)
    monkeypatch.setattr(h, "set_code_span_attributes", lambda **kw: None)
    monkeypatch.setattr(h, "CodeRepo", lambda: state["repo"])
    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: NS)

    async def _decisions(org: str, trunk: str, paths: Any, *, limit: int, **kw: Any) -> Any:
        state["decision_reads"].append(list(paths))
        served = [
            _decision("design/b", ["src/b.py"]),
            _decision("rules/bc", ["src/b.py", "src/c.py"], constraint=True),
        ]
        return code_plane_reads.DecisionRows(served, [_decision("design/left", ["src/c.py"])])

    async def _op(op: str, body: dict[str, Any]) -> dict[str, Any]:
        assert op == "code.conventions"
        state["conventions"].append(body)
        state["contexts"].append((ch.current_query_tag(), ch.quota_key_var.get()))
        if "conventions" in state.get("fail", ()):
            raise RuntimeError("conventions down")
        if "slow" in state.get("fail", ()):
            await state["release"].wait()
        if "noted" in state.get("fail", ()):
            degradations.partial("code_index", "wide_callers_unread", "callers down")
        return {"rules": state.get("rules", RULES)}

    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _decisions)
    monkeypatch.setattr(h, "call_code_op", _op)
    monkeypatch.setattr(reading, "_CONVENTIONS_RUNNING", {})
    note_budget_shape("")
    degradations.begin()
    return state


async def _brief(**inp: Any) -> tuple[Any, dict[str, Any]]:
    out = await h.handle_code_review_brief(CodeReviewBriefInput(pr_number=7, **inp))
    return out, response_body(OP, {}, out)


def _walk(steps: list[dict[str, Any]]) -> list[tuple[str, int, str]]:
    return [(s["qualified_name"] or s["path"], s["depth"], s["role"]) for s in steps]


@pytest.mark.asyncio
async def test_steps_follow_the_calls_and_the_stored_rows_stay_as_built(
    wired: dict[str, Any],
) -> None:
    out, body = await _brief(order="reading")
    sym = out.sections["symbols"]
    assert out.order == "reading" and body["order"] == "reading" and sym["order"] == "reading"
    assert _walk(sym["steps"]) == [
        ("a", 0, "entry"),
        ("b", 1, "callee"),
        ("c", 2, "callee"),
        ("tests/test_a.py", 0, "test"),
    ]
    first, test = sym["steps"][1], sym["steps"][-1]
    assert {k: v for k, v in first.items() if k not in ("decisions", "conventions")} == {
        "step": 2,
        "kind": "symbol",
        "path": "src/b.py",
        "qualified_name": "b",
        "start_line": 2,
        "end_line": 7,
        "depth": 1,
        "role": "callee",
        "called_by": ["a"],
    }
    assert (test["kind"], test["qualified_name"], test["start_line"], test["end_line"]) == (
        "test",
        "",
        0,
        0,
    )
    assert sym["reading_causes"] == []
    # the rows are the stored ones, in the stored order
    assert sym["rows"] == MERGED["sections"]["symbols"]["rows"]
    assert current_budget_shape() == "reading"
    # one read of the files' functions for the ids, one of the calls among them
    assert wired["repo"].reads == [
        ("functions_for_paths", ["src/c.py", "src/a.py", "src/b.py"]),
        ("call_edges_among", ["id-a", "id-b", "id-c"]),
    ]


@pytest.mark.asyncio
async def test_decisions_attach_by_the_files_they_were_found_on_and_conventions_by_path(
    wired: dict[str, Any],
) -> None:
    out, _ = await _brief(order="reading")
    steps = {s["qualified_name"] or s["path"]: s for s in out.sections["symbols"]["steps"]}

    def ref(key: str, kind: str = "decision") -> dict[str, Any]:
        tags = "decision, constraint" if kind == "constraint" else "decision"
        line = f"- {key} [{tags}]: Keep it simple."
        return {"memory_key": key, "namespace": NS, "kind": kind, "line": line}

    via = {"via": "path", "run_id": ""}
    assert steps["b"]["decisions"] == [ref("design/b") | via, ref("rules/bc", "constraint") | via]
    # the rows the rationale's row cap left out attach too, after the served ones
    assert steps["c"]["decisions"] == [
        ref("rules/bc", "constraint") | via,
        ref("design/left") | via,
    ]
    assert steps["a"]["decisions"] == [] and steps["tests/test_a.py"]["decisions"] == []
    # the rows that show a break on the step's file, then a lead on a directory above it;
    # a violated rule's row for what the PR got right, and a satisfied or not_applicable
    # rule, are dropped
    assert [r["verdict"] for r in RULES] == ["violated", "unusual", "satisfied", "not_applicable"]
    assert steps["c"]["conventions"] == [
        {"rule": "wide_callers_untested", "verdict": "violated", "line": "3: c"},
        LEAD,
    ]
    assert steps["a"]["conventions"] == [LEAD] and steps["b"]["conventions"] == [LEAD]
    assert steps["tests/test_a.py"]["conventions"] == []
    # one memory read, shared with the rationale section; one conventions call, by number
    assert wired["decision_reads"] == [["src/a.py", "src/b.py", "src/c.py", "tests/test_a.py"]]
    assert [r["memory_key"] for r in out.sections["rationale"]["rows"]] == [
        "rules/bc",
        "design/b",
    ]
    assert wired["conventions"] == [ASKED | {"pr_number": 7}]


def test_a_lead_on_a_directory_reaches_each_step_under_it_after_the_files_own() -> None:
    def conv(rule: str, line: str = "") -> dict[str, Any]:
        return {"rule": rule, "verdict": "violated", "line": line}

    lead = {"rule": "changelog_category", "verdict": "unusual", "line": ""}
    by_path = {"src/Storages": [lead], "src/Storages/A.cpp": [conv("one")]}
    assert reading._conventions_on(by_path, "src/Storages/A.cpp") == [conv("one"), lead]
    assert reading._conventions_on(by_path, "src/Storages/Sub/B.cpp") == [lead]
    assert reading._conventions_on(by_path, "src/StoragesX/A.cpp") == []
    by_path["src/Storages/A.cpp"] = [conv(n) for n in ("one", "two", "three", "four")]
    assert reading._conventions_on(by_path, "src/Storages/A.cpp") == [
        conv(n) for n in ("one", "two", "three")
    ]


def test_a_steps_conventions_put_each_rules_first_row_and_a_violation_ahead() -> None:
    def conv(rule: str, line: str = "") -> dict[str, Any]:
        return {"rule": rule, "verdict": "violated", "line": line}

    # a lead on a top-level file is on the file itself, ahead of the rule evaluated after it
    lead = {"rule": "changelog_category", "verdict": "unusual", "line": ""}
    assert reading._conventions_on({"CMakeLists.txt": [lead, conv("late")]}, "CMakeLists.txt") == [
        conv("late"),
        lead,
    ]
    # three rows of one rule do not push another rule's row, or the lead, off the step
    many = [conv("setting_history", str(n)) for n in range(3)]
    by_path = {"src/Core/Settings.cpp": [*many, conv("error_code_declared")], "src/Core": [lead]}
    assert reading._conventions_on(by_path, "src/Core/Settings.cpp") == [
        many[0],
        conv("error_code_declared"),
        lead,
    ]


@pytest.mark.asyncio
async def test_a_files_decisions_and_conventions_ride_on_its_first_step_only(
    wired: dict[str, Any],
) -> None:
    payload = _payload([_symbol("b", "src/b.py", 2), _symbol("b2", "src/b.py", 9)])
    wired["repo"] = _Repo(payload, [])
    out, _ = await _brief(order="reading", tier="trivial")
    sym = out.sections["symbols"]
    first, second = sym["steps"][:2]
    assert (first["qualified_name"], second["qualified_name"]) == ("b", "b2")
    assert [d["memory_key"] for d in first["decisions"]] == ["design/b", "rules/bc"]
    assert first["conventions"] == [LEAD]
    assert second["decisions"] == [] and second["conventions"] == []
    # the untested `c` is not among the rows, so no step shows its break
    assert sym["reading_causes"] == ["conventions_left_out:1"]


@pytest.mark.asyncio
async def test_breaks_no_step_shows_are_counted_as_a_cause(wired: dict[str, Any]) -> None:
    # a DECLARE in a settings file's macro list is in no function, so the file has no
    # symbol row and no step; four undeclared codes on `a`'s file leave one past its three
    declare = cv.ev("src/Core/Settings.cpp", 12, "DECLARE(UInt64, x, 1, '', 0)", kind="new")
    history = cv.RuleResult("setting_history", verdict=cv.VIOLATED, evidence=[declare])
    codes = [cv.ev("src/a.py", n, f"raise E{n}") for n in range(1, 5)]
    errors = cv.RuleResult("error_code_declared", verdict=cv.VIOLATED, evidence=codes)
    wired["rules"] = [history.as_dict(), errors.as_dict()]
    out, body = await _brief(order="reading")
    sym = out.sections["symbols"]
    assert [c["line"] for c in sym["steps"][0]["conventions"]] == [
        f"{n}: raise E{n}" for n in range(1, 4)
    ]
    assert sym["reading_causes"] == ["conventions_left_out:2"]
    assert "degraded" not in body


@pytest.mark.asyncio
async def test_a_test_name_an_earlier_pr_holds_is_on_the_new_test_files_step(
    wired: dict[str, Any],
) -> None:
    # the merged PR adds `04652_x.sh`; an earlier PR's `04652_x.sql` holds the name
    new, held = (f"tests/queries/0_stateless/04652_x.{ext}" for ext in ("sh", "sql"))
    payload = _payload([_symbol("a", "src/a.py", 1)])
    payload["sections"]["paths"]["rows"].append({"path": new, "class": "test"})
    wired["repo"] = _Repo(payload, [])
    merged_at = "2026-09-05 00:00:00"
    names = cr.rule_stateless_test_number(
        cr.new_stateless_tests([new], {new: "A"}),
        [held, new],  # the index at the merge holds both
        {held: (90, "2026-08-01 00:00:00"), new: (7, merged_at)},
        merged_at=merged_at,
        max_number=0,
        preexisting={held},
    )
    wired["rules"] = [names.as_dict()]
    out, _ = await _brief(order="reading")
    steps = {s["qualified_name"] or s["path"]: s for s in out.sections["symbols"]["steps"]}
    line = f"name held by {held}, added by #90"
    assert steps[new]["conventions"] == [
        {"rule": "stateless_test_number", "verdict": "violated", "line": line}
    ]
    assert steps["a"]["conventions"] == [] and steps["tests/test_a.py"]["conventions"] == []


@pytest.mark.asyncio
async def test_rules_that_answer_unknown_are_counted_as_a_cause(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # no ledger row and no mirror: every rule answers unknown, which reads as no break
    wired["rules"] = [_unknown(r) for r in cr.BREAK_RULES]
    out, body = await _brief(order="reading")
    sym = out.sections["symbols"]
    assert sym["reading_causes"] == [f"conventions_unknown:{len(cr.BREAK_RULES)}"]
    assert all(s["conventions"] == [] for s in sym["steps"])
    assert "degraded" not in body
    # an answer with a rule that did not decide serves the reads of the next minute
    wired["rules"] = [*RULES, _unknown("setting_history")]
    out, _ = await _brief(order="reading")
    assert out.sections["symbols"]["reading_causes"] == sym["reading_causes"]
    assert len(wired["conventions"]) == 1
    # then a read asks again, as the ledger or the mirror may decide the rule by then; the
    # rules that decided keep their rows beside the count of those that did not
    clock = ManualClock(t=time.monotonic() + reading._CONVENTIONS_UNDECIDED_TTL_S + 1)
    monkeypatch.setattr(ttl_cache, "time", clock)
    out, _ = await _brief(order="reading")
    sym = out.sections["symbols"]
    assert sym["reading_causes"] == ["conventions_unknown:1"]
    assert sym["steps"][0]["conventions"] != []
    assert len(wired["conventions"]) == 2


def test_a_step_carries_the_first_three_decisions_on_its_file_and_no_other_path_is_kept() -> None:
    from server.memory.app.code_plane_reads import DecisionRows

    served = [_decision(f"design/{i}", ["src/b.py", "src/x.py"]) for i in range(4)]
    read = h.RationaleRead(NS, ["src/b.py", "src/x.py"], DecisionRows(served, []))
    out = reading._decisions_by_path(read, {"src/b.py", "src/c.py"})
    assert list(out) == ["src/b.py"]
    assert [r["memory_key"] for r in out["src/b.py"]] == ["design/0", "design/1", "design/2"]


@pytest.mark.asyncio
async def test_a_tier_without_the_rationale_still_reads_the_step_decisions_once(
    wired: dict[str, Any],
) -> None:
    out, _ = await _brief(order="reading", tier="trivial")
    assert "rationale" not in out.sections and out.order == "reading"
    steps = {s["qualified_name"] or s["path"]: s for s in out.sections["symbols"]["steps"]}
    assert [d["memory_key"] for d in steps["b"]["decisions"]] == ["design/b", "rules/bc"]
    assert len(wired["decision_reads"]) == 1


@pytest.mark.asyncio
async def test_step_files_past_the_rationale_read_path_cap_are_a_cause(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_review_brief_rationale_paths", 1)
    out, _ = await _brief(order="reading", tier="trivial")
    # source files first: only src/a.py is read, so b, c and the test file are not
    assert wired["decision_reads"] == [["src/a.py"]]
    assert out.sections["symbols"]["reading_causes"] == ["decisions_paths_left:3"]
    monkeypatch.setattr(settings, "code_review_brief_rationale_paths", 4)
    out, _ = await _brief(order="reading", tier="trivial")
    assert out.sections["symbols"]["reading_causes"] == []


@pytest.mark.asyncio
async def test_a_slow_conventions_read_is_a_cause_and_its_answer_serves_the_next_read(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reading, "_CONVENTIONS_WAIT_S", 0.05)
    wired["fail"], wired["release"] = {"slow"}, asyncio.Event()
    out, body = await _brief(order="reading")
    sym = out.sections["symbols"]
    assert sym["reading_causes"] == ["conventions_timed_out"]
    assert _walk(sym["steps"])[:3] == [("a", 0, "entry"), ("b", 1, "callee"), ("c", 2, "callee")]
    assert all(s["conventions"] == [] for s in sym["steps"])
    assert "code.review_brief: conventions_timed_out (0.05s)" in body["degraded"]
    assert out.complete is False
    # a read while the call runs joins it rather than starting another
    out, _ = await _brief(order="reading")
    assert out.sections["symbols"]["reading_causes"] == ["conventions_timed_out"]
    assert len(wired["conventions"]) == 1
    # the call runs on past the cut, and its answer serves the next read with no call
    wired["release"].set()
    await asyncio.gather(*reading._CONVENTIONS_RUNNING.values())
    degradations.begin()
    out, body = await _brief(order="reading")
    sym = out.sections["symbols"]
    assert sym["reading_causes"] == [] and sym["steps"][0]["conventions"] == [LEAD]
    assert len(wired["conventions"]) == 1 and "degraded" not in body
    # a brief built at another indexed commit asks again
    wired["repo"].payload = MERGED | {"indexed_commit": "c" * 40}
    await _brief(order="reading")
    assert len(wired["conventions"]) == 2


@pytest.mark.asyncio
async def test_a_slow_call_with_an_undecided_rule_still_serves_the_next_read(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reading, "_CONVENTIONS_WAIT_S", 0.05)
    wired["fail"], wired["release"] = {"slow"}, asyncio.Event()
    wired["rules"] = [*RULES, _unknown("setting_history")]
    out, _ = await _brief(order="reading")
    assert out.sections["symbols"]["reading_causes"] == ["conventions_timed_out"]
    wired["release"].set()
    await asyncio.gather(*reading._CONVENTIONS_RUNNING.values())
    degradations.begin()
    out, body = await _brief(order="reading")
    assert out.sections["symbols"]["reading_causes"] == ["conventions_unknown:1"]
    assert len(wired["conventions"]) == 1 and "degraded" not in body


@pytest.mark.asyncio
async def test_at_the_running_calls_cap_a_read_starts_no_conventions_call(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reading, "_CONVENTIONS_WAIT_S", 0.05)
    monkeypatch.setattr(reading, "_CONVENTIONS_CALLS_MAX", 1)
    wired["fail"], wired["release"] = {"slow"}, asyncio.Event()
    out, _ = await _brief(order="reading")
    assert out.sections["symbols"]["reading_causes"] == ["conventions_timed_out"]
    # another brief while the one call the cap allows runs past its read's cut
    other = MERGED | {"indexed_commit": "c" * 40}
    wired["repo"].payload = other
    degradations.begin()
    out, body = await _brief(order="reading")
    sym = out.sections["symbols"]
    assert sym["reading_causes"] == ["conventions_busy"]
    assert all(s["conventions"] == [] for s in sym["steps"])
    assert "code.review_brief: conventions_busy (1 running)" in body["degraded"]
    assert out.complete is False and len(wired["conventions"]) == 1
    # a read of the brief whose call runs still joins it
    wired["repo"].payload = MERGED
    out, _ = await _brief(order="reading")
    assert out.sections["symbols"]["reading_causes"] == ["conventions_timed_out"]
    assert len(wired["conventions"]) == 1
    # once it ends, the other brief calls
    wired["release"].set()
    await asyncio.gather(*reading._CONVENTIONS_RUNNING.values())
    wired["repo"].payload = other
    out, _ = await _brief(order="reading")
    assert "conventions_busy" not in out.sections["symbols"]["reading_causes"]
    assert len(wired["conventions"]) == 2


@pytest.mark.asyncio
async def test_the_conventions_call_carries_no_context_of_the_read_that_started_it(
    wired: dict[str, Any],
) -> None:
    tag, key = ch.query_tag_var.set("code.review_brief"), ch.quota_key_var.set(f"{ORG}:alice")
    try:
        await _brief(order="reading")
    finally:
        ch.query_tag_var.reset(tag)
        ch.quota_key_var.reset(key)
    # its answer is every read's: tagged as its own and charged to the org
    assert wired["contexts"] == [("code.review_brief.conventions", f"{ORG}:")]


@pytest.mark.asyncio
async def test_a_failed_or_noted_conventions_read_is_served_once_and_not_kept(
    wired: dict[str, Any],
) -> None:
    wired["fail"] = {"conventions"}
    out, body = await _brief(order="reading")
    assert out.sections["symbols"]["reading_causes"] == ["conventions_failed"]
    assert "code.review_brief: conventions_failed (RuntimeError)" in body["degraded"]
    # a call that noted a degradation serves its rows with the note, and the next read asks
    # again
    degradations.begin()
    wired["fail"] = {"noted"}
    for _ in range(2):
        out, body = await _brief(order="reading")
        assert out.sections["symbols"]["steps"][0]["conventions"] == [LEAD]
        assert "code_index: wide_callers_unread (callers down)" in body["degraded"]
    assert len(wired["conventions"]) == 3


@pytest.mark.asyncio
async def test_a_failed_edge_read_serves_every_row_as_an_entry_point_in_file_order(
    wired: dict[str, Any],
) -> None:
    wired["repo"].edges_raise = RuntimeError("edges down")
    out, body = await _brief(order="reading")
    sym = out.sections["symbols"]
    assert sym["reading_causes"] == ["edges_unread"]
    assert _walk(sym["steps"]) == [
        ("a", 0, "entry"),
        ("b", 0, "entry"),
        ("c", 0, "entry"),
        ("tests/test_a.py", 0, "test"),
    ]
    assert [s["end_line"] for s in sym["steps"]] == [6, 7, 8, 0]  # the extents were read
    assert "code_index: reading_edges_unread (RuntimeError)" in body["degraded"]
    assert out.complete is False


@pytest.mark.asyncio
async def test_unread_definitions_serve_every_row_as_an_entry_point_with_no_extent(
    wired: dict[str, Any],
) -> None:
    wired["repo"].functions_raise = RuntimeError("symbols down")
    out, body = await _brief(order="reading")
    sym = out.sections["symbols"]
    assert sym["reading_causes"] == ["ids_unread"]
    assert _walk(sym["steps"]) == [
        ("a", 0, "entry"),
        ("b", 0, "entry"),
        ("c", 0, "entry"),
        ("tests/test_a.py", 0, "test"),
    ]
    assert {s["end_line"] for s in sym["steps"]} == {0}
    # no ids, so no read of the calls among them
    assert [name for name, _ in wired["repo"].reads] == ["functions_for_paths"]
    assert "code_index: reading_ids_unread (RuntimeError)" in body["degraded"]


@pytest.mark.asyncio
async def test_a_cut_at_the_pair_cap_or_the_id_cap_is_a_cause(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.store.index import edges

    # as many pairs as the cap: the read is whole
    monkeypatch.setattr(reading, "_EDGE_ROWS", 2)
    out, _ = await _brief(order="reading")
    sym = out.sections["symbols"]
    assert sym["reading_causes"] == []
    assert _walk(sym["steps"])[:3] == [("a", 0, "entry"), ("b", 1, "callee"), ("c", 2, "callee")]
    # one pair past the cap: the pair past it is left out, and its callee reads as an entry
    monkeypatch.setattr(reading, "_EDGE_ROWS", 1)
    out, _ = await _brief(order="reading")
    sym = out.sections["symbols"]
    assert sym["reading_causes"] == ["edges_cut"]
    assert _walk(sym["steps"])[:3] == [("a", 0, "entry"), ("b", 1, "callee"), ("c", 0, "entry")]
    # more ids than one read binds
    monkeypatch.setattr(reading, "_EDGE_ROWS", 2000)
    monkeypatch.setattr(edges, "EDGE_READ_IDS_MAX", 2)
    out, _ = await _brief(order="reading")
    assert out.sections["symbols"]["reading_causes"] == ["edges_cut"]


@pytest.mark.asyncio
async def test_an_open_pr_without_a_posted_post_image_reads_its_head_conventions(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    head = "f" * 40

    async def _head(*a: Any) -> tuple[str, str]:
        return head, ""

    monkeypatch.setattr(h, "_open_head", _head)
    payload = _payload([_symbol("a", "src/a.py", 1)], overlay=True, merge_sha="", head_sha=head)
    wired["repo"] = _Repo(payload, [])
    out, _ = await _brief(order="reading", open=True, tier="trivial")
    assert out.order == "reading"
    assert wired["conventions"] == [ASKED | {"head_sha": head}]


@pytest.mark.asyncio
async def test_a_failed_or_refused_decision_read_is_a_cause(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import code_plane_reads

    async def _refused(*a: Any, **kw: Any) -> Any:
        return code_plane_reads.DecisionRows([], [], refused=True)

    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _refused)
    out, _ = await _brief(order="reading")
    assert out.sections["symbols"]["reading_causes"] == ["decisions_unread"]

    async def _raises(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("memory down")

    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _raises)
    out, _ = await _brief(order="reading")
    assert out.sections["symbols"]["reading_causes"] == ["decisions_unread"]
    assert out.sections["rationale"]["status"] == rb.FAILED
    assert all(s["decisions"] == [] for s in out.sections["symbols"]["steps"])

    # a read not made for a request narrowed to one user or session
    async def _narrowed(*a: Any, **kw: Any) -> Any:
        return code_plane_reads.DecisionRows([], [], narrowed=True)

    monkeypatch.setattr(code_plane_reads, "decisions_for_paths", _narrowed)
    out, _ = await _brief(order="reading")
    assert out.sections["symbols"]["reading_causes"] == ["decisions_unread"]
    assert all(s["decisions"] == [] for s in out.sections["symbols"]["steps"])


@pytest.mark.asyncio
async def test_no_repository_for_the_namespace_is_a_cause_without_a_rationale_section(
    wired: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app import memory_links

    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: "")
    out, _ = await _brief(order="reading", tier="trivial")
    sym = out.sections["symbols"]
    assert "rationale" not in out.sections and sym["reading_causes"] == ["decisions_unread"]
    assert all(s["decisions"] == [] for s in sym["steps"]) and wired["decision_reads"] == []


@pytest.mark.asyncio
async def test_a_read_that_serves_no_symbols_section_keeps_the_stored_order(
    wired: dict[str, Any],
) -> None:
    out, body = await _brief(order="reading", sections=["paths"])
    assert out.order == "stored" and "order" not in body
    assert list(out.sections) == ["paths"]
    assert wired["repo"].reads == [] and wired["conventions"] == []
    assert wired["decision_reads"] == [] and current_budget_shape() == ""


@pytest.mark.asyncio
async def test_the_default_read_is_answered_as_before(wired: dict[str, Any]) -> None:
    out, body = await _brief()
    assert out.order == "stored" and "order" not in body
    assert {"order", "steps", "reading_causes"}.isdisjoint(body["sections"]["symbols"])
    assert wired["repo"].reads == [] and wired["conventions"] == []
    assert current_budget_shape() == ""
    # asking for the stored order by name is the same answer
    _, named = await _brief(order="stored")
    assert {**named, "trace_run_id": ""} == {**body, "trace_run_id": ""}


@pytest.mark.asyncio
async def test_the_conventions_call_starts_no_mirror_clone(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app import conventions

    asked: list[tuple[list[str], bool]] = []

    async def _handler(inp: Any, *, clone: bool = True) -> dict[str, Any]:
        asked.append((inp.rules, clone))
        return {}

    monkeypatch.setattr(conventions, "handle_code_conventions", _handler)
    await h.call_code_op("code.conventions", ASKED | {"pr_number": 7})
    assert asked == [(list(cr.BREAK_RULES), False)]


def test_the_reading_shape_covers_a_conventions_call_run_to_its_cut_after_a_build() -> None:
    # on a miss the order's reads follow the build, which the base budget prices
    cut_ms = reading._CONVENTIONS_WAIT_S * 1000
    assert OP.shape_budgets_p99_ms["reading"] >= OP.budget_p99_ms + cut_ms


@pytest.mark.asyncio
async def test_the_steps_are_counted_in_the_tokens_served(wired: dict[str, Any]) -> None:
    stored, _ = await _brief()
    out, _ = await _brief(order="reading")
    extra = rb.estimate_tokens(out.sections["symbols"]["steps"])
    assert extra > 0
    assert out.tokens_used == stored.tokens_used + extra
    assert out.sections["symbols"]["tokens"] == stored.sections["symbols"]["tokens"] + extra


@pytest.mark.asyncio
async def test_steps_cover_only_the_rows_the_budget_served(wired: dict[str, Any]) -> None:
    # the last stored row is the budget's first cut, and it leaves room for the others' steps
    rows = [_symbol("a", "src/a.py", 1), _symbol("b", "src/b.py", 2)]
    wired["repo"] = _Repo(_payload([*rows, _symbol("c", "src/c.py", 3, why="x" * 2000)]), [])
    out, _ = await _brief(order="reading", sections=["symbols"], token_budget=400)
    sym = out.sections["symbols"]
    assert sym["truncated"] and sym["rows"] == rows
    assert [s["qualified_name"] or s["path"] for s in sym["steps"]] == ["a", "b", "tests/test_a.py"]
    # the trimmed `c`'s break is on no step
    assert sym["reading_causes"] == ["conventions_left_out:1", "not_ordered:1"]
    assert out.tokens_used <= 400


@pytest.mark.asyncio
async def test_a_budget_covers_the_steps_their_references_first_then_the_last_steps(
    wired: dict[str, Any],
) -> None:
    full, _ = await _brief(order="reading", sections=["symbols"])
    steps = full.sections["symbols"]["steps"]
    rows_tokens = full.tokens_used - rb.estimate_tokens(steps)
    # the decisions and conventions on a, b and c, the steps' order
    assert [len(s["decisions"]) + len(s["conventions"]) for s in steps] == [1, 3, 4, 0]
    bare = [s | {"decisions": [], "conventions": []} for s in steps]

    async def within(budget: int) -> dict[str, Any]:
        out, _ = await _brief(order="reading", sections=["symbols"], token_budget=budget)
        sym = out.sections["symbols"]
        # the rows are those the stored order serves under the same budget
        assert sym["rows"] == full.sections["symbols"]["rows"] and not sym["truncated"]
        assert out.tokens_used <= budget
        return sym

    # room for every step and for the references of all but the last step that has some
    sym = await within(rows_tokens + rb.estimate_tokens([*steps[:2], *bare[2:]]))
    assert sym["steps"] == [*steps[:2], *bare[2:]]
    assert sym["reading_causes"] == ["step_refs_cut:4"]
    # room for the first step's references only
    sym = await within(rows_tokens + rb.estimate_tokens([steps[0], *bare[1:]]))
    assert sym["steps"] == [steps[0], *bare[1:]]
    assert sym["reading_causes"] == ["step_refs_cut:7"]
    # room for the first two steps with no references: the last steps go too
    sym = await within(rows_tokens + rb.estimate_tokens(bare[:2]))
    assert sym["steps"] == bare[:2]
    assert sym["reading_causes"] == ["step_refs_cut:8", "steps_cut:2"]
    # no room at all: the rows are served, and no step
    sym = await within(rows_tokens)
    assert sym["steps"] == [] and sym["reading_causes"] == ["step_refs_cut:8", "steps_cut:4"]


@pytest.mark.asyncio
async def test_a_function_an_open_pr_adds_has_no_id_and_reads_as_an_entry_point(
    wired: dict[str, Any],
) -> None:
    diff = "diff --git a/src/n.py b/src/n.py\n--- /dev/null\n+++ b/src/n.py\n@@ -0,0 +1 @@\n+x\n"
    payload = _payload(
        [_symbol("a", "src/a.py", 1), _symbol("n", "src/n.py", 1, via="added")],
        overlay=True,
        merge_sha="",
        head_sha="f" * 40,
    )
    # the indexed head has a function of the added one's name, which `a` calls
    wired["repo"] = _Repo(payload, [("id-a", "id-n")])
    out, _ = await _brief(order="reading", open=True, pr_files={"src/n.py": "x\n"}, pr_diff=diff)
    sym = out.sections["symbols"]
    assert _walk(sym["steps"]) == [
        ("a", 0, "entry"),
        ("n", 0, "entry"),
        ("tests/test_a.py", 0, "test"),
    ]
    assert sym["steps"][1]["end_line"] == 0
    assert wired["repo"].reads[0] == ("functions_for_paths", ["src/a.py"])
    # the posted post-image's files and diff are what the conventions read
    assert wired["conventions"] == [ASKED | {"files": ["src/n.py"], "diff": diff}]
