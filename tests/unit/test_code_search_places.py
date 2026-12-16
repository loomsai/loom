"""A `code.search` reply over MCP lists places: where each result is, what it
defines, why it ranked and its matching lines. Source comes with `bodies: "auto"`."""

from __future__ import annotations

from typing import Any

import pytest

import server.transport.lean_results as lr
from server.code.app.search.shared import page_plan
from server.code.domain.units import CodeUnit, budget_units, estimate_json_tokens
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import code_lean
from server.transport.code_lean import lean_code
from server.transport.mcp_call import _validated_input

FRESH = {
    "branch": "main",
    "commit": "c15ee82f1020ed8261a2add694a46519457e2d2a",
    "indexed_at": "2026-09-24T23:19:56",
    "lag_commits": 0,
    "stale": False,
    "status": "fresh",
}
SAVE = (
    "def save(self):\n"
    "    for field in self.fields:\n"
    "        # the relationship's key changed: clear the cached relationship\n"
    "        field.delete_cached_value(self)\n"
    "    self.save_base()\n"
)


def _unit(path: str, body: str, start: int = 10, **fields: Any) -> dict[str, Any]:
    return {
        "unit_id": f"id-{path}",
        "path": path,
        "start_line": start,
        "end_line": start + len(body.splitlines()) - 1,
        "symbol": f"pkg.{path.removesuffix('.py')}::f",
        "kind": "function",
        "body": body,
        "elided": False,
        "tier": "treesitter",
        "score": 0.03,
        **fields,
    }


def _reply(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "results": results,
        "route": "hybrid",
        "next_cursor": "c" * 274,
        "has_more": True,
        "abstain": False,
        "retrieval_risk": "low",
        "retrieval_confidence": 0.91,
        "matched_files": 0,
        "as_of": FRESH,
        "trace_run_id": "t",
    }


def _two() -> list[dict[str, Any]]:
    return [
        _unit(
            "base.py",
            SAVE,
            via="both",
            lexical_rank=2,
            vector_rank=62,
            amp=20,
            fan_in=15,
            callees=[{"name": "pkg.base::save_base", "path": "base.py", "line": 14}],
        ),
        _unit("state.py", "def clear(self):\n    self.cache = {}\n", via="vector", vector_rank=5),
    ]


def test_the_default_reply_is_places_without_paging_or_index_bookkeeping() -> None:
    query = {"query": "clear the cached relationship when the key changed"}
    out = lr.mcp_op_result("code.search", _reply(_two()), query, None)
    first, second = out["results"]
    assert first == {
        "path": "base.py",
        "start_line": 10,
        "end_line": 14,
        "symbol": "pkg.base::f",
        "kind": "function",
        "reason": "words #2, meaning #62",
        "lines": [
            "12: # the relationship's key changed: clear the cached relationship",
            "13: field.delete_cached_value(self)",
        ],
    }
    assert second["reason"] == "meaning #5" and second["lines"] == ["10: def clear(self):"]
    assert set(out) == {
        "results",
        "has_more",
        "retrieval_risk",
        "retrieval_confidence",
        "as_of",
        "trace_run_id",
    }
    assert out["as_of"] == {"commit": "c15ee82f1"} and out["trace_run_id"] == "t"


def test_source_comes_with_bodies_auto_and_cards_stay_places() -> None:
    query = {"query": "clear the cached relationship"}
    asked = lr.mcp_op_result("code.search", _reply(_two()), {**query, "bodies": "auto"}, None)
    assert [row["body"] for row in asked["results"]] == [row["body"] for row in _two()]
    assert asked["results"][0]["callees"] == ["pkg.base::save_base"]
    assert asked["next_cursor"] == "c" * 274 and asked["as_of"]["branch"] == "main"
    cards = [
        {**row, "body": "", "elided": True, "granularity": "card", "next": "code.symbol name=f"}
        for row in _two()
    ]
    none = lr.mcp_op_result("code.search", _reply(cards), {**query, "bodies": "none"}, None)
    assert [set(row) for row in none["results"]] == [
        {"path", "start_line", "end_line", "symbol", "kind", "reason"}
    ] * 2
    assert "next_cursor" not in none
    full = lr.mcp_op_result("code.search", _reply(_two()), {**query, "explain": True}, None)
    assert full["results"][0]["unit_id"] and full["route"] == "hybrid"


def test_matching_lines_are_few_short_in_source_order_and_numbered_only_on_whole_bodies() -> None:
    body = "".join(f"    quota_{i} = usage_limit({i})  # {'x' * 200}\n" for i in range(6))
    whole = _unit("quota.py", "def quota():\n" + body, start=100)
    query = {"query": "where is the quota usage_limit set"}
    lines = lean_code("code.search", _reply([whole, _unit("b.py", "x = 1\n")]), query)["results"][
        0
    ]["lines"]
    assert len(lines) == code_lean.PLACE_MATCHING_LINES
    assert [line.split(":")[0] for line in lines] == ["101", "102"]
    assert all(len(line) <= code_lean.PLACE_LINE_CHARS + len("101: ") for line in lines)
    skeleton = _unit(
        "cls.py",
        "class Quota:\n    def usage_limit(self):\n    # … body elided (indexed as its own chunk) …\n",
        kind="class_skeleton",
    )
    skeleton["end_line"] = 400
    out = lean_code(
        "code.search", _reply([skeleton, whole]), {"query": "quota usage_limit elided chunk"}
    )
    assert out["results"][0]["lines"] == ["class Quota:", "def usage_limit(self):"]
    assert "lines" not in lean_code("code.search", _reply(_two()), {"query": "zz"})["results"][0]


@pytest.mark.parametrize(
    "marker",
    [
        "// … continued from UInt64 Quota::usageLimit(const Account & account)\n",
        "/* … continued from .quota-usage-limit {\n",
        "    /* … body elided (indexed as its own chunk) … */\n",
        "    // … body elided (indexed as its own chunk) …\n",
        "… continued at line 61\n",
    ],
)
def test_a_line_the_chunker_wrote_is_no_matching_line_in_any_language(marker: str) -> None:
    source = "    return account.quota().usageLimit();\n"
    piece = _unit("Quota.cpp", marker + source + "    // the limit\n")
    query = {"query": "quota usage limit continued body elided chunk"}
    lines = lean_code("code.search", _reply([piece, _unit("b.py", "x = 1\n")]), query)["results"][
        0
    ]["lines"]
    assert [line.split(": ", 1)[1] for line in lines] == [
        source.strip(),
        "// the limit",
    ]


def test_places_fit_the_budget_and_a_call_can_set_its_own() -> None:
    line = "    quota_usage = quota_usage_limit(account, period)  # the quota a period allows\n"
    rows = [
        _unit(f"dir/module_{i}.py", "def quota_usage():\n" + line * 3, lexical_rank=i + 1)
        for i in range(25)
    ]
    query = {"query": "quota usage limit of an account", "top_k": 25}
    out = lean_code("code.search", {**_reply(rows), "has_more": False}, query)
    places = out["results"]
    assert estimate_json_tokens(places) <= settings.code_search_places_token_budget
    assert 1 < len(places) < 25 and out["has_more"] is True
    assert [row["path"] for row in places] == [row["path"] for row in rows[: len(places)]]
    assert not any("lines" in row for row in places), "lines leave before places do"
    fewer = lean_code("code.search", _reply(rows[:8]), query)["results"]
    assert len(fewer) == 8 and "lines" in fewer[0] and "lines" not in fewer[-1]
    unlimited = lean_code("code.search", _reply(rows), {**query, "token_budget": 0})["results"]
    assert len(unlimited) == 25 and all(len(row["lines"]) == 2 for row in unlimited)
    asked = lean_code("code.search", _reply(rows), {**query, "token_budget": "300"})["results"]
    assert estimate_json_tokens(asked) <= 300 < estimate_json_tokens(places)


def _served(arguments: dict[str, Any], rows: list[dict[str, Any]]) -> Any:
    """The MCP reply to `arguments` when the index holds `rows`: the op's own budgeting
    of the validated call, then the reply shaping."""
    call = _validated_input(1, OPERATIONS_BY_NAME["code.search"], arguments, "r")
    plan = page_plan(call)
    units, _ = budget_units(
        [CodeUnit.model_validate(row) for row in rows], plan.token_budget, bodies=plan.bodies
    )
    served = [unit.model_dump(mode="json") for unit in units]
    return lr.mcp_op_result("code.search", _reply(served), arguments, None)


def test_a_finite_budget_bounds_the_places_and_keeps_their_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = "    quota_usage = quota_usage_limit(account, period)  # the quota a period allows\n"
    rows = [_unit(f"dir/module_{i}.py", "def quota_usage():\n" + line * 40) for i in range(15)]
    query = {"query": "quota usage limit of an account"}
    default = _served(query, rows[:5])["results"]
    assert all(len(place["lines"]) == 2 for place in default)
    # a body is about 900 tokens: the op's own budgeting of 800 would serve cards
    assert _served({**query, "token_budget": 800}, rows[:5])["results"] == default
    larger = _served({**query, "top_k": 15, "token_budget": 1500}, rows)["results"]
    assert len(larger) == 15 and all("lines" in place for place in larger)
    assert estimate_json_tokens(larger) <= 1500
    # a reply with source is the op's page, within the op's budget
    source = {**query, "bodies": "auto"}
    assert all(row["body"] for row in _served(source, rows[:5])["results"])
    for asked in ({**source, "token_budget": 800}, {**query, "explain": True, "token_budget": 800}):
        assert not any(row.get("body") for row in _served(asked, rows[:5])["results"])
    monkeypatch.setattr(settings, "code_search_token_budget", 800)
    assert _served(query, rows[:5])["results"] == default
    assert not any(row.get("body") for row in _served(source, rows[:5])["results"])


def test_a_short_word_matches_a_whole_word_or_identifier_part_not_inside_a_word() -> None:
    body = (
        "def store(other):\n"
        "    offset = format(other)\n"
        "    cache.set(offset)\n"
        "    setQuota(for_user)\n"
        "    free_symbols = offset\n"
    )
    rows = [_unit("store.py", body), _unit("b.py", "x = 1\n")]
    out = lean_code("code.search", _reply(rows), {"query": "the set for"})
    assert out["results"][0]["lines"] == ["12: cache.set(offset)", "13: setQuota(for_user)"]
    longer = lean_code("code.search", _reply(rows), {"query": "symbol"})
    assert longer["results"][0]["lines"] == ["14: free_symbols = offset"]


def test_search_places_limit_the_query_words_used_for_matching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_unit("a.py", "cache = {}\nreturn relationship\n"), _unit("b.py", "x = 1\n")]
    query = {"query": "cache relationship"}
    assert lean_code("code.search", _reply(rows), query)["results"][0]["lines"] == [
        "10: cache = {}",
        "11: return relationship",
    ]

    monkeypatch.setattr(settings, "code_search_places_query_max_words", 1)
    assert lean_code("code.search", _reply(rows), query)["results"][0]["lines"] == [
        "11: return relationship",
    ]


def test_the_first_place_carries_short_source_only_when_nothing_competes() -> None:
    query = {"query": "save"}
    alone = lean_code("code.search", _reply([_unit("a.py", SAVE, via="symbol")]), query)
    assert alone["results"] == [
        {
            "path": "a.py",
            "start_line": 10,
            "end_line": 14,
            "symbol": "pkg.a::f",
            "kind": "function",
            "reason": "exact name",
            "body": SAVE,
        }
    ]
    lead = code_lean.TOP_SOURCE_LEAD
    for second, has_source in ((0.03 / lead, True), (0.03 / (lead - 0.3), False)):
        rows = [_unit("a.py", SAVE), _unit("b.py", SAVE, score=second)]
        first, runner_up = lean_code("code.search", _reply(rows), query)["results"]
        assert ("body" in first) is has_source and ("lines" in first) is not has_source
        assert "body" not in runner_up
    long = _unit("a.py", SAVE * (settings.code_search_places_source_max_lines // 5 + 1))
    assert "body" not in lean_code("code.search", _reply([long]), query)["results"][0]
    # two namespaces rank on separate scales: a score lead across them is no lead
    rows = [_unit("a.py", SAVE, namespace="code-a"), _unit("b.py", SAVE, score=0.01)]
    assert "body" not in lean_code("code.search", _reply(rows), query)["results"][0]


def test_a_pasted_issue_matches_lines_by_its_longest_words() -> None:
    issue = " ".join(f"word{i}" for i in range(500)) + " delete_cached_value"
    row = _unit("base.py", SAVE)
    out = lean_code("code.search", _reply([row, _unit("b.py", "x = 1\n")]), {"query": issue})
    assert out["results"][0]["lines"] == ["13: field.delete_cached_value(self)"]


def test_a_paging_call_keeps_its_cursor_and_a_stale_index_every_staleness_field() -> None:
    stale = {**FRESH, "stale": True, "status": "stale", "lag_commits": 23}
    out = lean_code(
        "code.search",
        {**_reply(_two()), "as_of": stale, "abstain": True, "matched_files": 3},
        {"query": "clear", "cursor": "c" * 274},
    )
    assert out["next_cursor"] == "c" * 274
    assert out["as_of"]["stale"] is True and out["as_of"]["lag_commits"] == 23
    assert out["as_of"]["branch"] == "main"
    assert out["abstain"] is True and out["matched_files"] == 3


def test_a_paging_call_keeps_every_place_of_the_page_its_cursor_continues_after() -> None:
    line = "    quota_usage = quota_usage_limit(account, period)  # the quota a period allows\n"
    rows = [_unit(f"dir/module_{i}.py", "def quota_usage():\n" + line * 3) for i in range(25)]
    query = {"query": "quota usage limit of an account", "top_k": 25}
    first = lean_code("code.search", {**_reply(rows), "has_more": False}, query)
    assert len(first["results"]) < 25 and first["has_more"] is True
    paged = lean_code(
        "code.search", {**_reply(rows), "has_more": False}, {**query, "cursor": "c" * 274}
    )
    assert [place["path"] for place in paged["results"]] == [row["path"] for row in rows]
    assert not any("lines" in place for place in paged["results"]), "lines still leave"
    assert "has_more" not in paged and paged["next_cursor"] == "c" * 274
