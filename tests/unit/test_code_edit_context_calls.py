"""code.edit_context serves, on a definition a name resolved to alone, its production
callers (`callers`, the `uses_brief` block without test sites) and the repository's own
functions it calls with their signatures (`callees`)."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

import pytest

from server.code.domain.index.test_gate import TEST_PATH_PATTERN
from server.observability import degradations
from server.settings import settings
from tests.unit.code_edit_fakes import GET_IN_X, EditRepo, code_plane_on, edit_row, run_edit_context

OPEN = edit_row("open", "pkg.a.x::open_reader", "pkg/a/x.py")
PARSE = {**edit_row("parse", "pkg.a.p::parse", "pkg/a/p.py"), "signature": "def parse(text)"}


def _edge(frm: str, frm_name: str, to: str, to_name: str, path: str, line: int) -> dict[str, Any]:
    return {
        "tier": "treesitter",
        "edge_kind": "calls",
        "from_symbol_id": frm,
        "from_qualified_name": frm_name,
        "to_symbol_id": to,
        "to_qualified_name": to_name,
        "path": path,
        "line": line,
        "confidence": 1.0,
        "own": 1,
    }


# `get` is called from production code and from a test, and calls `parse` and itself
INTO_GET = [
    _edge("main", "pkg.app::main", "get-x", "pkg.a.x::Reader::get", "pkg/app.py", 7),
    _edge("t", "tests.test_x::test_get", "get-x", "pkg.a.x::Reader::get", "tests/test_x.py", 3),
]
OUT_OF_GET = [
    _edge("get-x", "pkg.a.x::Reader::get", "parse", "pkg.a.p::parse", "pkg/a/x.py", 12),
    _edge("get-x", "pkg.a.x::Reader::get", "get-x", "pkg.a.x::Reader::get", "pkg/a/x.py", 14),
]


class CallsRepo(EditRepo):
    """EditRepo with the edge and symbol reads the calls block makes, and a stats
    table whose fan-in the production block ignores; `fail` names a direction whose
    edge read raises."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        edges: list[dict[str, Any]],
        *,
        fan_in: int = 0,
        fail: str = "",
    ) -> None:
        super().__init__(rows)
        self.edges = edges
        self.fan_in = fan_in
        self.fail = fail
        self.callee_reads: list[list[str]] = []

    async def symbol_stats(self, org: str, ns: str, ids: list[str]) -> dict[str, Any]:
        if not self.fan_in:
            return {}
        return {sid: {"fan_in_name": self.fan_in} for sid in ids}

    async def edges_for_symbols(
        self, org: str, ns: str, ids: list[str], *, direction: str, **kw: Any
    ) -> list[dict[str, Any]]:
        if direction == self.fail:
            raise RuntimeError("edge read failed")
        if direction == "callees":
            self.callee_reads.append(list(ids))
            return [e for e in self.edges if e["from_symbol_id"] in ids]
        rows = [e for e in self.edges if e["to_symbol_id"] in ids]
        if kw.get("tests_only"):
            rows = [e for e in rows if e["path"].startswith("tests/")]
        if kw.get("production_only"):  # the store's filter, before the limit
            rows = [e for e in rows if not re.search(TEST_PATH_PATTERN, e["path"])]
        return rows[: kw.get("limit", 200)]

    async def live_call_misses_for_names(
        self, org: str, ns: str, names: list[str], **_kw: Any
    ) -> list[dict[str, Any]]:
        return []

    async def symbols_by_ids(self, org: str, ns: str, ids: list[str]) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["symbol_id"] in ids]


@pytest.fixture(autouse=True)
def _intel_on(monkeypatch):
    code_plane_on(monkeypatch)


def test_a_definition_carries_its_production_callers_and_own_callees():
    repo = CallsRepo([GET_IN_X, PARSE], [*INTO_GET, *OUT_OF_GET])
    out = run_edit_context(repo, name="pkg/a/x.py:get")
    (unit,) = out.definitions
    assert unit.callers["count"] == 2
    assert [(s["path"], s["line"], s["caller"]) for s in unit.callers["top"]] == [
        ("pkg/a/x.py", 14, "pkg.a.x::Reader::get"),
        ("pkg/app.py", 7, "pkg.app::main"),
    ], "the test call site is `examples`' to serve"
    assert unit.callees == [
        {"name": "pkg.a.p::parse", "signature": "def parse(text)", "path": "pkg/a/x.py", "line": 12}
    ], "a recursive call is not a callee"
    assert not unit.callees_truncated
    assert [e["path"] for e in unit.examples] == ["tests/test_x.py"]
    wire = unit.model_dump()
    assert "callers" in wire and "callees_truncated" not in wire


def test_the_calls_blocks_are_counted_in_tokens_returned(monkeypatch):
    from server.code.app.symbol import symbol as handler
    from server.code.domain.units import estimate_json_tokens

    repo = CallsRepo([GET_IN_X, PARSE], [*INTO_GET, *OUT_OF_GET])
    out = run_edit_context(repo, name="pkg/a/x.py:get")
    (unit,) = out.definitions
    calls = {"callers": unit.callers, "callees": unit.callees, "callees_truncated": False}

    async def no_calls(*_args: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(handler, "edit_calls", no_calls)
    bare = run_edit_context(repo, name="pkg/a/x.py:get")
    assert not bare.definitions[0].callers
    assert out.tokens_returned - bare.tokens_returned == estimate_json_tokens(calls)


def _callers_of_get(paths: list[str]) -> list[dict[str, Any]]:
    return [
        _edge(f"c{i}", f"pkg.c::caller{i}", "get-x", "pkg.a.x::Reader::get", path, 3)
        for i, path in enumerate(paths)
    ]


def test_a_hub_answers_the_hub_marker(monkeypatch):
    from server.code.app import symbol_uses

    monkeypatch.setattr(settings, "code_symbol_uses_hub_fan_in", 5)
    prod = _callers_of_get([f"pkg/m{i}.py" for i in range(symbol_uses.READ_CAP)])
    tests = _callers_of_get([f"tests/t{i}.py" for i in range(100)])
    repo = CallsRepo([GET_IN_X, PARSE], [*prod, *tests, *OUT_OF_GET], fan_in=40)
    (unit,) = run_edit_context(repo, name="pkg/a/x.py:get").definitions
    # a read capped among the production sites; the floor counts the sites it read
    assert unit.callers == {
        "count_floor": symbol_uses.READ_CAP,
        "skipped": "hub",
        "epistemic": "lower_bound",
    }
    assert [c["name"] for c in unit.callees] == ["pkg.a.p::parse"]


def test_a_name_called_mostly_from_tests_is_no_production_hub(monkeypatch):
    from server.code.app import symbol_uses

    monkeypatch.setattr(settings, "code_symbol_uses_hub_fan_in", 5)
    layouts = ["tests/t{}.py", "spec/s{}_spec.rb", "MyLib.Tests/Foo{}Tests.cs"]
    tests = _callers_of_get([layouts[i % 3].format(i) for i in range(symbol_uses.READ_CAP + 100)])
    # the stats table's fan-in counts all of them: the production answer does not use it
    repo = CallsRepo([GET_IN_X, PARSE], [*tests, *INTO_GET, *OUT_OF_GET], fan_in=700)
    (unit,) = run_edit_context(repo, name="pkg/a/x.py:get").definitions
    assert "skipped" not in unit.callers and unit.callers["count"] == 2
    assert {s["path"] for s in unit.callers["top"]} == {"pkg/a/x.py", "pkg/app.py"}


@pytest.mark.parametrize("fail", ["callers", "callees"])
def test_a_failing_read_degrades_without_failing_the_op(fail):
    notes: list[str] = []
    repo = CallsRepo([GET_IN_X, PARSE], [*INTO_GET, *OUT_OF_GET], fail=fail)
    out = run_edit_context(
        repo, after=lambda: notes.extend(degradations.current()), name="pkg/a/x.py:get"
    )
    (unit,) = out.definitions
    assert unit.body == "<body get-x>"
    effect = "uses_leg_dropped" if fail == "callers" else "edit_callees_dropped"
    assert any(n.startswith(f"code_index: {effect}") for n in notes), notes
    if fail == "callers":
        assert not unit.callers and unit.callees
    else:
        assert unit.callers["count"] == 2 and not unit.callees


def test_several_definitions_carry_no_calls():
    other = edit_row("get-lib", "lib.b::Cache::get", "lib/b.py")
    repo = CallsRepo([GET_IN_X, other, PARSE], [*INTO_GET, *OUT_OF_GET])
    out = run_edit_context(repo, name="get")
    assert len(out.definitions) == 2
    assert not any(u.callers or u.callees for u in out.definitions)
    assert not repo.callee_reads


def test_a_batch_reads_each_names_calls():
    into_open = _edge("main", "pkg.app::main", "open", "pkg.a.x::open_reader", "pkg/app.py", 9)
    repo = CallsRepo([GET_IN_X, OPEN, PARSE], [*INTO_GET, *OUT_OF_GET, into_open])
    out = run_edit_context(repo, names=["pkg/a/x.py:get", "pkg/a/x.py:open_reader"])
    by_id = {u.unit_id: u for u in out.definitions}
    assert [s["line"] for s in by_id["get-x"].callers["top"]] == [14, 7]
    assert [s["line"] for s in by_id["open"].callers["top"]] == [9]
    assert [c["name"] for c in by_id["get-x"].callees] == ["pkg.a.p::parse"]
    assert not by_id["open"].callees
    assert sorted(map(tuple, repo.callee_reads)) == [("get-x",), ("open",)]


class _TwoTierRepo:
    """A Python callee the compiler tier names with the `()` placeholder under its own
    id; the parser tier's row of it has the parameters. `fail` makes the parser read
    raise. The callee read returns, in the store's order, `own_callees` compiler rows,
    `library` compiler rows to library calls, `copies` (the parser's rows at the first
    library sites the compiler bound) and `parser_only` (own callees only the parser
    resolved)."""

    def __init__(
        self,
        *,
        fail: bool = False,
        own_callees: int = 1,
        library: int = 0,
        copies: int = 0,
        parser_only: int = 0,
    ) -> None:
        self.fail = fail
        self.own_callees = own_callees
        self.library = library
        self.copies = copies
        self.parser_only = parser_only
        self.compiler = {
            "symbol_id": "scip-parse",
            "tier": "scip",
            "kind": "function",
            "qualified_name": "pkg.a.p::parse",
            "path": "pkg/a/p.py",
            "start_line": 5,
            "end_line": 5,
            "signature": "()",
        }
        self.parser = {
            **self.compiler,
            "symbol_id": "ts-parse",
            "tier": "treesitter",
            "start_line": 4,
            "end_line": 9,
            "signature": "(text: str, *, strict: bool = False)",
        }

    async def edges_for_symbols(self, org: str, ns: str, ids: list[str], **_: Any) -> list:
        own = [
            {
                **_edge(
                    "get-x",
                    "pkg.a.x::Reader::get",
                    "scip-parse",
                    f"pkg.a.p::parse{i or ''}",
                    "pkg/a/x.py",
                    12 + i,
                ),
                "tier": "scip",
            }
            for i in range(self.own_callees)
        ]
        lib = [
            {
                **_edge(
                    "get-x",
                    "pkg.a.x::Reader::get",
                    f"lib{i}",
                    f"builtins::f{i}",
                    "pkg/a/x.py",
                    40 + i,
                ),
                "tier": "scip",
                "own": 0,
            }
            for i in range(self.library)
        ]
        # the parser's guesses at library sites the compiler bound, read last
        copies = [{**e, "tier": "treesitter", "own": 1} for e in lib[: self.copies]]
        # own callees only the parser resolved, at sites the compiler did not bind
        parser_only = [
            {
                **_edge(
                    "get-x",
                    "pkg.a.x::Reader::get",
                    f"ts-helper{i}",
                    f"pkg.a.h::helper{i}",
                    "pkg/a/x.py",
                    200 + i,
                ),
                "tier": "treesitter",
            }
            for i in range(self.parser_only)
        ]
        return own + lib + copies + parser_only

    async def symbols_by_ids(self, org: str, ns: str, ids: list[str]) -> list[dict[str, Any]]:
        return [dict(self.compiler)] if "scip-parse" in ids else []

    async def parser_definitions(self, org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        if self.fail:
            raise RuntimeError("parser read failed")
        return [dict(self.parser)] if "pkg.a.p::parse" in kw["qualified_names"] else []


GET_HEAD = [{**edit_row("get", "pkg.a.x::Reader::get", "pkg/a/x.py"), "symbol_id": "get-x"}]


async def _callees(repo: Any, org: str, ns: str, head: list[dict[str, Any]]) -> Any:
    """The callee read and the signature fill as `edit_calls` runs them, unbounded."""
    from server.code.app.symbol.edit_calls import _callee_read, _with_signatures

    read = await _callee_read(repo, org, ns, head)
    if read is None:
        return None
    return await _with_signatures(repo, org, ns, read, seconds=5), read.truncated


@pytest.mark.asyncio
async def test_a_callee_whose_compiler_row_has_no_signature_reads_the_parsers():
    answered = await _callees(_TwoTierRepo(), "o", "n", GET_HEAD)
    assert answered == (
        [
            {
                "name": "pkg.a.p::parse",
                "signature": "(text: str, *, strict: bool = False)",
                "path": "pkg/a/x.py",
                "line": 12,
            }
        ],
        False,
    )


@pytest.mark.asyncio
async def test_a_failed_parser_read_serves_the_callee_without_its_signature():
    with degradations.scoped():
        answered = await _callees(_TwoTierRepo(fail=True), "o", "n", GET_HEAD)
        notes = degradations.current()
    assert answered is not None and answered[0][0]["signature"] == ""
    assert any("edit_callee_signatures_dropped" in n for n in notes), notes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("own", "library", "copies", "parser_only", "truncated"),
    [
        (9, 0, 0, 0, True),
        (2, 62, 0, 0, False),
        (6, 50, 8, 0, False),
        (2, 56, 0, 6, True),
    ],
    ids=[
        "more own callees than listed",
        "a full read of library calls after the own ones",
        "a full read ending in parser copies of compiler-bound sites",
        "a full read cut among callees only the parser resolved",
    ],
)
async def test_callees_truncated_says_the_body_calls_more_of_its_own(
    own, library, copies, parser_only, truncated
):
    from server.code.app.symbol.edit_calls import CALLEE_READ_CAP

    assert own + library + copies + parser_only <= CALLEE_READ_CAP
    repo = _TwoTierRepo(own_callees=own, library=library, copies=copies, parser_only=parser_only)
    answered = await _callees(repo, "o", "n", GET_HEAD)
    assert answered is not None and answered[1] is truncated


def test_a_shared_id_join_marks_a_real_empty_parameter_list():
    from server.code.domain.units import symbol_signature
    from server.code.store.index.symbol_rank import _shared_id_join

    # one id, so one signature: the compiler's `()` is the parser's, not the placeholder
    compiler = {
        "symbol_id": "s",
        "tier": "scip",
        "kind": "function",
        "path": "a.py",
        "qualified_name": "a::f",
        "start_line": 4,
        "end_line": 4,
        "signature": "()",
    }
    parser = {**compiler, "tier": "treesitter", "start_line": 3, "end_line": 9}
    assert symbol_signature(dict(compiler)) == ""
    joined = _shared_id_join(dict(compiler), parser)
    assert joined["signature_tier"] == "treesitter" and symbol_signature(joined) == "()"


def test_a_slow_callee_read_keeps_the_callers(monkeypatch):
    class SlowCallees(CallsRepo):
        async def edges_for_symbols(self, org, ns, ids, *, direction, **kw):
            if direction == "callees":
                await asyncio.sleep(1)
            return await super().edges_for_symbols(org, ns, ids, direction=direction, **kw)

    monkeypatch.setattr(settings, "code_enrich_timeout_s", 0.2)
    notes: list[str] = []
    repo = SlowCallees([GET_IN_X, PARSE], [*INTO_GET, *OUT_OF_GET])
    out = run_edit_context(
        repo, after=lambda: notes.extend(degradations.current()), name="pkg/a/x.py:get"
    )
    (unit,) = out.definitions
    assert unit.callers["count"] == 2 and unit.callees == []
    assert any("enrichment_skipped" in n for n in notes), notes


def test_a_callers_read_that_failed_leaves_the_key_off_the_wire():
    repo = CallsRepo([GET_IN_X, PARSE], [*INTO_GET, *OUT_OF_GET], fail="callers")
    (unit,) = run_edit_context(repo, name="pkg/a/x.py:get").definitions
    wire = unit.model_dump()
    assert unit.callers == {} and "callers" not in wire and wire["callees"]


@pytest.mark.asyncio
async def test_an_edit_read_of_a_type_reads_no_calls():
    from server.code.app.symbol.edit_calls import edit_calls

    reader = {**edit_row("Reader", "pkg.a.x::Reader", "pkg/a/x.py"), "kind": "class"}

    class Recording(CallsRepo):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            self.reads: list[str] = []

        async def symbol_stats(self, org, ns, ids):
            self.reads.append("stats")
            return {}

        async def edges_for_symbols(self, org, ns, ids, *, direction, **kw):
            self.reads.append(direction)
            return []

    repo = Recording([reader], [*INTO_GET, *OUT_OF_GET])
    assert await edit_calls(repo, "o", "n", [reader]) == {}
    assert repo.reads == []


@pytest.mark.asyncio
async def test_a_slow_signature_read_keeps_the_callees(monkeypatch):
    from server.code.app.symbol.edit_calls import edit_calls

    class SlowParser(_TwoTierRepo):
        async def parser_definitions(self, org, ns, **kw):
            await asyncio.sleep(1)
            return []

    class Repo(CallsRepo):
        """Callers from CallsRepo, callees and signatures from the slow two-tier fake."""

        def __init__(self) -> None:
            super().__init__([GET_IN_X], INTO_GET)
            self.callee_side = SlowParser()

        async def edges_for_symbols(self, org, ns, ids, *, direction, **kw):
            if direction == "callees":
                return await self.callee_side.edges_for_symbols(org, ns, ids)
            return await super().edges_for_symbols(org, ns, ids, direction=direction, **kw)

        async def symbols_by_ids(self, org, ns, ids):
            return await self.callee_side.symbols_by_ids(org, ns, ids)

        async def parser_definitions(self, org, ns, **kw):
            return await self.callee_side.parser_definitions(org, ns, **kw)

    monkeypatch.setattr(settings, "code_enrich_timeout_s", 0.2)
    with degradations.scoped():
        out = await edit_calls(Repo(), "o", "n", GET_HEAD)
        notes = degradations.current()
    assert out["callees"] == [
        {"name": "pkg.a.p::parse", "signature": "", "path": "pkg/a/x.py", "line": 12}
    ]
    assert "callers" in out and any("enrichment_skipped" in n for n in notes), notes


@pytest.mark.asyncio
async def test_the_calls_leg_ends_within_one_bound(monkeypatch):
    from server.code.app.symbol.edit_calls import edit_calls

    class Slow(_TwoTierRepo):
        async def edges_for_symbols(self, org, ns, ids, **kw):
            await asyncio.sleep(0.5)  # most of the bound
            return await super().edges_for_symbols(org, ns, ids, **kw)

        async def parser_definitions(self, org, ns, **kw):
            await asyncio.sleep(2)
            return []

        async def symbol_stats(self, org, ns, ids):
            return {}

        async def live_call_misses_for_names(self, org, ns, names, **kw):
            return []

    monkeypatch.setattr(settings, "code_enrich_timeout_s", 0.6)
    started = time.monotonic()
    with degradations.scoped():
        out = await edit_calls(Slow(), "o", "n", GET_HEAD)
    # a slow callee read and a slow signature read share the one bound: about 0.6 s,
    # where a bound of its own for the signature fill would take about 1.1 s
    assert time.monotonic() - started < 0.85
    assert [c["signature"] for c in out["callees"]] == [""]


def test_two_spellings_of_one_definition_serve_one_unit_with_the_calls_one_read():
    # the bare and the path spelling are read apart; the callee read of the first fails
    class FirstCalleeReadFails(CallsRepo):
        async def edges_for_symbols(self, org, ns, ids, *, direction, **kw):
            if direction == "callees" and not self.callee_reads:
                self.callee_reads.append(list(ids))
                raise RuntimeError("edge read failed")
            return await super().edges_for_symbols(org, ns, ids, direction=direction, **kw)

    repo = FirstCalleeReadFails([GET_IN_X, PARSE], [*INTO_GET, *OUT_OF_GET])
    out = run_edit_context(repo, names=["get", "pkg/a/x.py:get"])
    assert len(repo.callee_reads) == 2, "each spelling read its calls"
    (unit,) = out.definitions
    assert [c["name"] for c in unit.callees] == ["pkg.a.p::parse"]
    assert unit.callers["count"] == 2
    assert [t.definition_indices for t in out.edit_targets] == [[0], [0]]
