"""code.symbol accepts `path:line`: a grep hit or review comment resolves to
the innermost function containing the line, body included, in one call."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from server.settings import settings

FUNCS = [
    {
        "symbol_id": "a",
        "qualified_name": "DB::Foo::bar",
        "name": "bar",
        "signature": "void bar(int)",
        "path": "src/Foo.cpp",
        "start_line": 10,
        "end_line": 40,
        "tier": "treesitter",
        "kind": "method",
    },
    {
        "symbol_id": "b",
        "qualified_name": "DB::Foo::bar::$lambda",
        "name": "$lambda",
        "signature": "",
        "path": "src/Foo.cpp",
        "start_line": 20,
        "end_line": 25,
        "tier": "treesitter",
        "kind": "function",
    },
    {
        "symbol_id": "d",
        "qualified_name": "DB::Foo::qux",
        "name": "qux",
        "signature": "int qux()",
        "path": "src/Foo.cpp",
        "start_line": 60,
        "end_line": 70,
        "tier": "treesitter",
        "kind": "method",
    },
]
# the compiler row for bar: single-line span (scip-clang emits no enclosing_range)
SCIP_BAR = {
    "symbol_id": "a2",
    "qualified_name": "DB::Foo::bar",
    "name": "bar",
    "signature": "void bar(int)",
    "path": "src/Foo.cpp",
    "start_line": 10,
    "end_line": 10,
    "tier": "scip",
    "kind": "method",
}
# another overload of bar in the same file, both tiers, and a declaration in the header
OVERLOAD = [
    {
        "symbol_id": "e",
        "qualified_name": "DB::Foo::bar",
        "name": "bar",
        "signature": "void bar()",
        "path": "src/Foo.cpp",
        "start_line": 80,
        "end_line": 90,
        "tier": "treesitter",
        "kind": "method",
    },
    {
        "symbol_id": "e2",
        "qualified_name": "DB::Foo::bar",
        "name": "bar",
        "signature": "",
        "path": "src/Foo.cpp",
        "start_line": 80,
        "end_line": 80,
        "tier": "scip",
        "kind": "method",
    },
]
HEADER_BAR = {**SCIP_BAR, "symbol_id": "h", "path": "src/Foo.h", "start_line": 5, "end_line": 5}


class _FakeRepo:
    def __init__(self) -> None:
        self.by_name: list[str] = []
        self.fuzzy: list[str] = []

    async def functions_for_paths(self, org, ns, paths, *, limit=400, **_kw):
        # both tiers, uncollapsed: the compiler rows were indexed at another commit
        rows = [*FUNCS, SCIP_BAR, *OVERLOAD]
        return [
            {**r, "extent_commit": "old" if r["tier"] == "scip" else "new"}
            for r in rows
            if r["path"] in paths
        ]

    async def symbols_by_name(self, org, ns, name, limit=10):
        self.by_name.append(name)
        rows = [r for r in [*FUNCS, *OVERLOAD] if r["qualified_name"] == name]
        if name == "DB::Foo::bar":
            rows = [SCIP_BAR, HEADER_BAR, *rows]
        if name == "Foo":  # a suffix match: a function and the lambda inside it
            rows = FUNCS[:2]
        return rows

    async def symbols_fuzzy(self, org, ns, needle, *, limit=25):
        self.fuzzy.append(needle)
        return []

    async def symbols_by_ids(self, org, ns, ids):
        return [r for r in FUNCS if r["symbol_id"] in ids]


def _run(name: str, **asked: Any) -> tuple[Any, _FakeRepo]:
    from server.code.api.models_symbol import CodeSymbolInput
    from server.code.app.symbol import outline
    from server.code.app.symbol import symbol as h

    fake = _FakeRepo()

    async def body(repo, org, ns, sym):
        return f"<body {sym['symbol_id']}>"

    async def go():
        with (
            patch.object(h, "CodeRepo", return_value=fake),
            patch.object(h, "symbol_body", new=body),
            patch.object(outline, "symbol_body", new=body),
            patch.object(h, "schedule_code_trace", new=lambda **k: None),
        ):
            return await h.handle_code_symbol(
                CodeSymbolInput(
                    name=name,
                    include_history=False,
                    include_examples=False,
                    include_lessons=False,
                    **asked,
                )
            )

    return asyncio.run(go()), fake


def _settings(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "n")


def test_path_line_resolves_innermost_function_with_body(monkeypatch):
    _settings(monkeypatch)
    out, fake = _run("./src/Foo.cpp:22")
    got = [(u.symbol, u.tier, u.start_line, u.end_line, u.body) for u in out.definitions]
    # innermost (lambda) first, then bar's parser row: bar has two overloads in each
    # tier, so it keeps its own identity and carries both compiler ids
    assert got == [
        ("DB::Foo::bar::$lambda", "treesitter", 20, 25, "<body b>"),
        ("DB::Foo::bar", "treesitter", 10, 40, "<body a>"),
    ]
    assert fake.by_name == [] and fake.fuzzy == []
    assert out.candidates == []
    # the enclosing function is the lambda's context, not a second answer to choose from
    assert out.ambiguous is False


def test_path_line_inside_one_function_is_that_function_alone(monkeypatch):
    """The other overload in the file and the header declaration share the name but are
    not the code at the line, so the line does not read as ambiguous."""
    _settings(monkeypatch)
    out, _ = _run("src/Foo.cpp:30")
    assert [(u.symbol, u.start_line, u.end_line) for u in out.definitions] == [
        ("DB::Foo::bar", 10, 40)
    ]
    assert out.ambiguous is False
    out, _ = _run("src/Foo.cpp:85")
    assert [(u.symbol, u.unit_id, u.start_line, u.end_line) for u in out.definitions] == [
        ("DB::Foo::bar", "e", 80, 90)
    ]
    assert out.ambiguous is False


def test_a_line_inside_one_overload_declines_the_uses_block(monkeypatch):
    """The overload row walks its file's compiler ids of the name, every overload's, so a
    count of its callers would count the other overloads' too."""
    _settings(monkeypatch)
    out, _ = _run("src/Foo.cpp:85", uses_brief=True)
    assert [u.unit_id for u in out.definitions] == ["e"]
    assert out.uses is None and out.uses_skipped == "several_definitions"


def test_path_line_at_file_scope_lists_nearest_functions(monkeypatch):
    _settings(monkeypatch)
    out, fake = _run("src/Foo.cpp:50")
    assert out.definitions == []
    # line 50 is 10 from bar's end (40) and 10 from qux's start (60); the lambda is 25 away
    assert [c["qualified_name"] for c in out.candidates][:2] == ["DB::Foo::bar", "DB::Foo::qux"]
    assert out.candidates[0]["start_line"] == 10 and out.candidates[0]["end_line"] == 40
    assert fake.fuzzy == [], "location misses do not fall through to fuzzy name search"


def test_a_name_that_matches_a_function_and_a_definition_inside_it_is_ambiguous(monkeypatch):
    """Only a `path:line` answer serves the definitions around the line as its context."""
    _settings(monkeypatch)
    out, _ = _run("Foo")
    assert {u.symbol for u in out.definitions} == {"DB::Foo::bar", "DB::Foo::bar::$lambda"}
    assert out.ambiguous is True


def test_plain_names_still_take_the_name_path(monkeypatch):
    _settings(monkeypatch)
    out, fake = _run("DB::Foo::bar")
    assert fake.by_name == ["DB::Foo::bar"]
    assert {u.tier for u in out.definitions} == {"scip", "treesitter"}
    assert {u.path for u in out.definitions} == {"src/Foo.cpp", "src/Foo.h"}


def test_parse_location_rejects_symbol_shapes():
    from server.code.app.symbol.resolve import _parse_location

    assert _parse_location("src/Foo.cpp:12") == ("src/Foo.cpp", 12)
    assert _parse_location("./src/Foo.cpp:12") == ("src/Foo.cpp", 12)
    assert _parse_location("DB::Foo::bar") is None
    assert _parse_location("Foo:12") is None, "no extension -> not a location"
    assert _parse_location("src/Foo.cpp") is None
    # route and package directories spell parameters, groups and scopes in their names
    route = "web/pages/api/[orgId]/(admin)/index.ts"
    assert _parse_location(f"{route}:32") == (route, 32)
    assert _parse_location("packages/@app/core/x.ts:4") == ("packages/@app/core/x.ts", 4)


def _at(rows: list[dict[str, Any]], line: int, path: str = "app/jobs.cc") -> list[dict[str, Any]]:
    from server.code.app.symbol.resolve import _symbols_at_location

    class _Rows:
        async def functions_for_paths(self, org, ns, paths, **_kw):
            return [r for r in rows if r["path"] in paths]

    return asyncio.run(_symbols_at_location(_Rows(), "o", "n", path, line))


# A compiler tier that writes a definition's span (scip-typescript); scip-clang writes
# one line.
_TS = "web/jobs.ts"


def _ts(row: dict[str, Any]) -> dict[str, Any]:
    """`row` on `_TS`, named as both TypeScript tiers name it: scoped by the file's path."""
    return {**row, "path": _TS, "qualified_name": f"{_TS}::{row['name']}"}


def _shape(found: list[dict[str, Any]]) -> list[tuple[str, str, int, int, Any]]:
    return [
        (r["qualified_name"], r["tier"], r["start_line"], r["end_line"], r.get("tier_ids"))
        for r in found
    ]


def _fn(sid: str, name: str, tier: str, start: int, end: int, commit: str) -> dict[str, Any]:
    return {
        "symbol_id": sid,
        "qualified_name": f"app::{name}",
        "name": name.rsplit("::", 1)[-1],
        "signature": "",
        "path": "app/jobs.cc",
        "start_line": start,
        "end_line": end,
        "tier": tier,
        "kind": "function",
        "extent_commit": commit,
    }


def test_the_compiler_row_of_another_commit_joins_its_only_parser_twin():
    """It keeps the compiler identity, whose call edges it carries, with the parser's
    extent and commit, so the body is read at the parser's commit."""
    rows = [
        {**_fn("p1", "flush", "treesitter", 40, 70, "new"), "signature": "void flush()"},
        {**_fn("c1", "flush", "scip", 44, 44, "old"), "signature": "(scip:0a1b)"},
    ]
    (joined,) = _at(rows, 60)
    assert _shape([joined]) == [("app::flush", "scip", 40, 70, ["c1", "p1"])]
    assert (joined["symbol_id"], joined["extent_commit"]) == ("c1", "new")
    assert joined["signature"] == "void flush()"


def test_a_typescript_definitions_tiers_join_across_commits():
    """The compiler tier spells a TypeScript definition as the parser does
    (`<path>::Class::method`), so its row joins its parser twin by the same rule."""
    path = "web/src/server/queue.ts"
    rows = [
        {**_fn("p1", "Queue::push", "treesitter", 10, 30, "new"), "path": path},
        {**_fn("c1", "Queue::push", "scip", 12, 12, "old"), "path": path},
    ]
    for r in rows:
        r["qualified_name"] = f"{path}::Queue::push"

    (joined,) = _at(rows, 20, path)
    assert (joined["symbol_id"], joined["tier_ids"], joined["start_line"]) == (
        "c1",
        ["c1", "p1"],
        10,
    )


def _scoped(sid: str, qualified: str, tier: str, start: int, end: int, commit: str) -> dict:
    return {
        **_fn(sid, qualified.rsplit("::", 1)[-1], tier, start, end, commit),
        "qualified_name": qualified,
    }


@pytest.mark.parametrize(
    ("new", "stale"),
    [
        ("app::B::size", "app::A::size"),  # in a namespace
        ("B::size", "A::size"),  # an out-of-class method outside any namespace
        ("b::f", "a::f"),  # a free function moved to another namespace
    ],
)
def test_a_stale_compiler_row_of_another_scope_lends_nothing_to_a_new_one(new, stale):
    """What the compiler last saw and what the parser reads now are two definitions:
    the new one keeps its own name and ids."""
    rows = [
        _scoped("p1", new, "treesitter", 10, 20, "new"),
        _scoped("c1", stale, "scip", 10, 10, "old"),
    ]

    (size,) = _at(rows, 15)
    assert (size["symbol_id"], size["qualified_name"]) == ("p1", new)
    assert not size.get("tier_ids")


def test_a_template_member_and_a_file_local_name_join_across_the_tiers_spellings():
    rows = [
        _fn("p1", "Queue<T>::push", "treesitter", 10, 30, "new"),
        _fn("c1", "Queue::push", "scip", 12, 12, "old"),
        _fn("p2", "Reader::open", "treesitter", 40, 50, "new"),
        {
            **_fn("c2", "Reader::open", "scip", 40, 40, "old"),
            "qualified_name": "app::$anonymous_namespace_app/jobs.cc::Reader::open",
        },
    ]
    assert [r["tier_ids"] for r in _at(rows, 20)] == [["c1", "p1"]]
    assert [r["tier_ids"] for r in _at(rows, 45)] == [["c2", "p2"]]


def test_the_spaceship_operator_is_a_name_not_a_template_argument_list():
    from server.code.app.symbol.resolve import _definition_key

    assert _definition_key({"qualified_name": "app::Map<K, V<int>>::find"}) == "app::Map::find"
    assert _definition_key({"qualified_name": "app::Key::operator<=>"}) == "app::Key::operator<=>"


def test_a_file_local_call_operator_joins_across_the_tiers_spellings():
    """The anonymous namespace is dropped without cutting the name at its parentheses."""
    rows = [
        _fn("p", "Less::operator()", "treesitter", 10, 20, "new"),
        {
            **_fn("c", "Less::operator()", "scip", 10, 10, "old"),
            "qualified_name": "app::$anonymous_namespace_app/jobs.cc::Less::operator()",
        },
    ]
    assert [r["tier_ids"] for r in _at(rows, 15)] == [["c", "p"]]


def test_overloads_keep_the_parser_identity_and_carry_every_compiler_id():
    """The compiler saw `flush()` at 10 and `flush(int)` at 45; since then lines were
    added above both, or one overload was replaced by another. Line numbers cannot tell
    which compiler row is which, so the line answers with the parser row, its own ids,
    and the overloads' compiler ids for the walks, which a lookup by name reaches too."""
    from server.code.app.symbol.resolve import walk_ids

    compilers = [
        _fn("c1", "flush", "scip", 10, 10, "old"),
        _fn("c2", "flush", "scip", 45, 45, "old"),
    ]
    rows = [
        *compilers,
        _fn("p1", "flush", "treesitter", 20, 50, "new"),
        _fn("p2", "flush", "treesitter", 55, 65, "new"),
    ]
    (first,) = _at(rows, 45)
    (second,) = _at(rows, 60)
    assert _shape([first, second]) == [
        ("app::flush", "treesitter", 20, 50, None),
        ("app::flush", "treesitter", 55, 65, None),
    ]
    assert walk_ids(first) == ["p1", "c1", "c2"]
    assert walk_ids(second) == ["p2", "c1", "c2"]


def test_a_definition_moved_past_another_keeps_its_own_compiler_row():
    """`B::size` moved above `A::size` since the compiler ran: each parser row still
    takes the compiler row of its own qualified name."""
    rows = [
        _fn("ca", "A::size", "scip", 10, 10, "old"),
        _fn("cb", "B::size", "scip", 40, 40, "old"),
        _fn("pb", "B::size", "treesitter", 10, 20, "new"),
        _fn("pa", "A::size", "treesitter", 40, 50, "new"),
    ]
    assert _shape(_at(rows, 15)) == [("app::B::size", "scip", 10, 20, ["cb", "pb"])]
    assert _shape(_at(rows, 45)) == [("app::A::size", "scip", 40, 50, ["ca", "pa"])]


def test_a_compiler_row_of_another_revision_does_not_claim_the_line():
    """The compiler indexed an older revision, where `drain` started at line 12; the
    parser's read of the live file has `enqueue` there, and line 35 is now blank."""
    rows = [
        _fn("p1", "enqueue", "treesitter", 12, 20, "new"),
        _fn("c1", "drain", "scip", 12, 12, "old"),
        _fn("c2", "enqueue", "scip", 4, 4, "old"),
        _fn("c3", "gone", "scip", 35, 35, "old"),
        _fn("p2", "drain", "treesitter", 22, 30, "new"),
    ]
    assert _shape(_at(rows, 12)) == [("app::enqueue", "scip", 12, 20, ["c2", "p1"])]
    assert _shape(_at(rows, 25)) == [("app::drain", "scip", 22, 30, ["c1", "p2"])]
    assert _at(rows, 35) == []


def test_parser_rows_of_several_commits_still_own_their_lines():
    """Ingest keeps an unchanged definition's row, and its commit, so one file's parser
    rows carry several commits; a compiler row of either commit lends to its own."""
    rows = [
        _fn("p1", "enqueue", "treesitter", 12, 20, "a"),
        _fn("p2", "drain", "treesitter", 22, 30, "c"),
        _fn("c1", "enqueue", "scip", 14, 14, "c"),
        _fn("c2", "drain", "scip", 9, 9, "a"),
    ]
    assert _shape(_at(rows, 15)) == [("app::enqueue", "scip", 12, 20, ["c1", "p1"])]
    assert _shape(_at(rows, 25)) == [("app::drain", "scip", 22, 30, ["c2", "p2"])]


def test_a_compiler_row_the_parser_does_not_hold_owns_a_line_only_without_parser_rows():
    """Its one-line span is its definition's name, which in a parsed file may have moved
    since the compiler ran; in a file the parser does not read, it is the only row."""
    rows = [
        _fn("p1", "enqueue", "treesitter", 12, 20, "new"),
        _fn("c1", "generated", "scip", 12, 12, "new"),
        _fn("c2", "generated_too", "scip", 30, 30, "new"),
    ]
    assert [r["symbol_id"] for r in _at(rows, 12)] == ["p1"]
    assert _at(rows, 30) == []
    assert _shape(_at(rows[1:], 30)) == [("app::generated_too", "scip", 30, 30, None)]


def test_rows_the_store_joined_by_a_shared_id_own_their_lines():
    """Both tiers can hash a definition to one id (a function without parameters); at
    one commit `_prefer_scip` keeps the compiler row with the parser's extent and the
    shared id in `tier_ids`. It owns its lines, and the file still counts as parsed, so a
    stale compiler row of another function claims none."""
    from server.code.store.index.symbol_rank import _prefer_scip

    rows = _prefer_scip(
        [
            _fn("x", "reset", "treesitter", 10, 30, "c"),
            _fn("x", "reset", "scip", 10, 10, "c"),
            _fn("g", "gone", "scip", 40, 40, "b"),
            _fn("s", "split", "scip", 12, 12, "b"),
        ]
    )
    assert _shape(_at(rows, 12)) == [("app::reset", "scip", 10, 30, ["x"])]
    assert _at(rows, 40) == []
    with_parser_row = [*rows, _fn("o", "other", "treesitter", 50, 60, "c")]
    assert _shape(_at(with_parser_row, 20)) == [("app::reset", "scip", 10, 30, ["x"])]
    # the store returns the tiers in either order
    compiler_first = _prefer_scip(
        [_fn("x", "reset", "scip", 10, 10, "c"), _fn("x", "reset", "treesitter", 10, 30, "c")]
    )
    assert _shape(_at(compiler_first, 15)) == [("app::reset", "scip", 10, 30, ["x"])]


def test_a_shared_id_across_commits_is_listed_once():
    rows = [_fn("x", "reset", "treesitter", 10, 30, "c"), _fn("x", "reset", "scip", 10, 10, "b")]
    assert _shape(_at(rows, 20)) == [("app::reset", "scip", 10, 30, ["x"])]
    overload = _fn("y", "reset", "scip", 40, 40, "b")
    (found,) = _at([*rows, overload], 20)
    assert _shape([found]) == [("app::reset", "treesitter", 10, 30, None)]
    assert found["overload_ids"] == ["y"]


def test_a_compiler_row_with_a_span_of_another_revision_claims_no_line():
    """Some converters write a definition's span, which may describe an older file: a
    function renamed since keeps its old compiler row, at the same span or a narrower
    one, and the line still answers the parser's definition alone. A compiler row of the
    parser row's name is its twin wherever its span sits."""
    load = _ts(_fn("p1", "load", "treesitter", 50, 60, "new"))
    for start, end in ((50, 60), (52, 58)):
        renamed = _ts(_fn("c1", "read", "scip", start, end, "old"))
        assert _shape(_at([load, renamed], 55, _TS)) == [
            (f"{_TS}::load", "treesitter", 50, 60, None)
        ]
    moved = _ts(_fn("c2", "load", "scip", 10, 20, "old"))
    assert _shape(_at([load, moved], 55, _TS)) == [(f"{_TS}::load", "scip", 50, 60, ["c2", "p1"])]
    assert _at([load, moved], 15, _TS) == []
    assert _shape(_at([moved], 15, _TS)) == [(f"{_TS}::load", "scip", 10, 20, None)]


def test_an_enclosing_definition_is_context_and_overloads_stay_alternatives():
    from server.code.api.models_symbol import CodeSymbolInput
    from server.code.app.symbol.symbol import _alternatives
    from server.code.domain.units import CodeUnit

    def unit(symbol, start, end, signature="", path="jobs/publish.py"):
        return CodeUnit(
            unit_id=f"{symbol}{signature}",
            path=path,
            start_line=start,
            end_line=end,
            symbol=symbol,
            signature=signature,
        )

    def at_line(units):
        return _alternatives(CodeSymbolInput(name="jobs/publish.py:80"), units)

    outer, inner = unit("jobs.publish::publish", 78, 86), unit("jobs.publish::publish::run", 79, 84)
    assert at_line([inner, outer]) == {("jobs.publish::publish::run", "")}
    elsewhere = unit("jobs.publish::publish", 78, 86, path="jobs/other.py")
    assert len(at_line([inner, elsewhere])) == 2
    overloads = [unit("app::get", 10, 20, "(int)"), unit("app::get", 10, 20, "(str)")]
    assert len(at_line(overloads)) == 2


def _touched(monkeypatch, file_rows, line):
    """`definition_links`' touched rows for the location `app/jobs.cc:line`, the store's
    read with revisions through `_prefer_scip`."""
    from server.code.app.symbol import test_links
    from server.code.store.index.symbol_rank import _prefer_scip

    class _Rows:
        async def functions_for_paths(self, org, ns, paths, **_kw):
            return _prefer_scip([dict(r) for r in file_rows if r["path"] in paths])

    async def no_links(repo, org, ns, found, *_a, **_kw):
        return test_links.Links()

    monkeypatch.setattr(test_links, "link_tests", no_links)
    seeds = _at([dict(r) for r in file_rows], line)
    found, _, _ = asyncio.run(test_links.definition_links(_Rows(), "o", "n", seeds, depth=1))
    return seeds, found


def _roots(found):
    from server.code.app.symbol import test_links

    roots, _ = test_links._seed_roots(found, found)
    return {sid: sorted(owners) for sid, owners in roots.items()}


def test_a_location_row_is_one_touched_definition_that_seeds_every_id(monkeypatch):
    """The walk reads the file's definitions as the location read does, so the touched
    definition is the location's row, one link state, and every id it carries seeds the
    walk under it."""
    file_rows = [
        _fn("p1", "flush", "treesitter", 20, 50, "new"),
        _fn("c1", "flush", "scip", 10, 10, "old"),
        _fn("c2", "flush", "scip", 45, 45, "old"),
    ]
    (seed,), found = _touched(monkeypatch, file_rows, 30)
    assert found == [seed]
    assert _roots(found) == {"p1": ["p1"], "c1": ["p1"], "c2": ["p1"]}


def test_an_overload_does_not_take_another_overloads_parser_row(monkeypatch):
    """A read without revisions joins each overload's compiler row to whichever parser
    row its old line sits in; the walk's read does not, so one overload's touched row
    holds no other overload's parser id."""
    file_rows = [
        _fn("p1", "flush", "treesitter", 10, 20, "new"),
        _fn("p2", "flush", "treesitter", 30, 40, "new"),
        _fn("c1", "flush", "scip", 10, 10, "old"),
        _fn("c2", "flush", "scip", 30, 30, "old"),
    ]
    _, found = _touched(monkeypatch, file_rows, 35)
    assert _roots(found) == {"p2": ["p2"], "c1": ["p2"], "c2": ["p2"]}


def test_a_definition_moved_past_another_keeps_its_own_ids_in_the_walk(monkeypatch):
    file_rows = [
        _fn("ca", "A::size", "scip", 10, 10, "old"),
        _fn("cb", "B::size", "scip", 40, 40, "old"),
        _fn("pb", "B::size", "treesitter", 10, 20, "new"),
        _fn("pa", "A::size", "treesitter", 40, 50, "new"),
    ]
    _, found = _touched(monkeypatch, file_rows, 15)
    assert _roots(found) == {"cb": ["cb"], "pb": ["cb"]}


def test_an_overloads_coverage_is_its_own_extent(monkeypatch):
    """`measured_definitions` reads a row's `tier_ids`: an overload's lent compiler ids
    are walk ids only, so another overload's extent is not its body."""
    from server.code.app import coverage_freshness as cf
    from server.code.app.symbol.resolve import walk_ids

    rows = [
        _fn("p1", "flush", "treesitter", 10, 20, "new"),
        _fn("p2", "flush", "treesitter", 30, 40, "new"),
        # lines of another commit: the store joins only rows of one commit
        _fn("c1", "flush", "scip", 10, 10, "old"),
        _fn("c2", "flush", "scip", 30, 30, "old"),
    ]
    (found,) = _at(rows, 35)
    assert found.get("tier_ids") is None and walk_ids(found) == ["p2", "c1", "c2"]

    class _Coverage:
        async def coverage_files_for(self, org, ns, paths):
            return {"app/jobs.cc": {"commit_sha": "new", "lines": "[[12, 13]]"}}

        async def functions_for_paths(self, org, ns, paths, **_kw):
            return [dict(r) for r in rows]

    async def identities(*_a, **_kw):
        return "new", {}

    monkeypatch.setattr(cf, "source_identities", identities)
    monkeypatch.setattr(cf, "verified_source", lambda *_a: True)
    measured = asyncio.run(cf.measured_definitions(_Coverage(), "o", "n", [found]))
    # lines 12-13 ran in the other overload's body only
    assert measured == {"p2": {"executed": False, "commit": "new", "body": [(31, 40)]}}


def test_the_candidates_near_a_line_are_the_files_live_definitions():
    """A line outside every function lists the nearest functions as candidates, read as the
    lookup reads the file: a stale compiler row on that line is not the nearest."""
    from server.code.app.symbol.resolve import _functions_near

    rows = [
        _fn("p1", "load", "treesitter", 10, 20, "new"),
        _fn("c9", "check", "scip", 30, 30, "old"),
    ]

    class _Rows:
        async def functions_for_paths(self, org, ns, paths, **_kw):
            return [dict(r) for r in rows]

    near = asyncio.run(_functions_near(_Rows(), "o", "n", "app/jobs.cc", 30))
    assert [r["symbol_id"] for r in near] == ["p1"]


def test_each_file_lends_its_own_compiler_rows():
    """Read for several files at once, a definition's compiler row joins the parser row of
    its own file, not a same-named definition's in another file."""
    from server.code.app.symbol.resolve import definitions_at_head

    rows = [
        _fn("p1", "flush", "treesitter", 10, 20, "new"),
        _fn("c1", "flush", "scip", 10, 10, "old"),
        {**_fn("p2", "flush", "treesitter", 30, 40, "new"), "path": "lib/jobs.cc"},
        {**_fn("c2", "flush", "scip", 30, 30, "old"), "path": "lib/jobs.cc"},
    ]

    class _Rows:
        async def functions_for_paths(self, org, ns, paths, **_kw):
            return [dict(r) for r in rows if r["path"] in paths]

    found = asyncio.run(definitions_at_head(_Rows(), "o", "n", ["app/jobs.cc", "lib/jobs.cc"]))
    assert sorted((r["path"], r["symbol_id"], r["tier_ids"]) for r in found) == [
        ("app/jobs.cc", "c1", ["c1", "p1"]),
        ("lib/jobs.cc", "c2", ["c2", "p2"]),
    ]


def test_the_file_neighbours_are_read_by_every_compiler_id_of_the_file(monkeypatch):
    """The neighbour read takes the ids of the edited file's other definitions: an untouched
    overload's lent compiler ids, and a compiler row the parser holds no twin of, which
    owns no line but carries call edges."""
    from server.code.app.symbol import test_links
    from server.code.store.index.symbol_rank import _prefer_scip

    file_rows = [
        _fn("p0", "load", "treesitter", 1, 8, "new"),
        _fn("p1", "flush", "treesitter", 10, 20, "new"),
        _fn("p2", "flush", "treesitter", 30, 40, "new"),
        _fn("c1", "flush", "scip", 12, 12, "old"),
        _fn("c2", "flush", "scip", 31, 31, "old"),
        _fn("cg", "generated", "scip", 50, 50, "old"),
    ]

    class _Rows:
        async def functions_for_paths(self, org, ns, paths, **_kw):
            return _prefer_scip([dict(r) for r in file_rows if r["path"] in paths])

    asked: list[str] = []

    class _Links(_Rows):
        async def test_files_calling(self, org, ns, definitions, *, limit):
            asked.extend(definitions)
            return []

    async def walk(*_a, **_kw):
        return {}, False

    async def coverage(*_a, **_kw):
        return {}, [], False

    async def named(*_a, **_kw):
        return []

    monkeypatch.setattr(test_links, "_walk", walk)
    monkeypatch.setattr(test_links, "_coverage", coverage)
    monkeypatch.setattr(test_links, "named_tests", named)
    seeds = _at([dict(r) for r in file_rows], 5)
    asyncio.run(test_links.definition_links(_Links(), "o", "n", seeds, depth=1))
    assert {"c1", "c2", "cg", "p1", "p2"} <= set(asked) and "p0" not in asked


def test_a_name_seed_of_an_overloads_compiler_row_is_walked_from_the_overload(monkeypatch):
    """A name lookup can seed a compiler row the file's overload rows carry as lent ids;
    the overload's row walks that id, so it is not a second touched definition."""
    file_rows = [
        _fn("p1", "flush", "treesitter", 10, 20, "new"),
        _fn("p2", "flush", "treesitter", 30, 40, "new"),
        _fn("c1", "flush", "scip", 10, 10, "old"),
        _fn("c2", "flush", "scip", 30, 30, "old"),
    ]
    from server.code.app.symbol import test_links
    from server.code.store.index.symbol_rank import _prefer_scip

    class _Rows:
        async def functions_for_paths(self, org, ns, paths, **_kw):
            return _prefer_scip([dict(r) for r in file_rows if r["path"] in paths])

    async def no_links(repo, org, ns, found, *_a, **_kw):
        return test_links.Links()

    monkeypatch.setattr(test_links, "link_tests", no_links)
    (overload,) = _at([dict(r) for r in file_rows], 35)
    # a name lookup's row: read without revisions, so it carries no `extent_commit`
    name_row = {k: v for k, v in file_rows[2].items() if k != "extent_commit"}
    seeds = [overload, name_row]
    found, _, _ = asyncio.run(test_links.definition_links(_Rows(), "o", "n", seeds, depth=1))
    assert [r["symbol_id"] for r in found] == ["p2"]


def test_a_twin_whose_compiler_line_moved_keeps_its_live_extent(monkeypatch):
    file_rows = [
        _fn("p1", "load", "treesitter", 43, 73, "new"),
        _fn("c1", "load", "scip", 40, 40, "old"),
    ]
    for compiler_line in (40, 50):  # above the body, and inside it
        file_rows[1] = _fn("c1", "load", "scip", compiler_line, compiler_line, "old")
        _, (touched,) = _touched(monkeypatch, file_rows, 60)
        assert (touched["symbol_id"], touched["start_line"], touched["end_line"]) == (
            "c1",
            43,
            73,
        )
        assert set(touched["tier_ids"]) == {"c1", "p1"}


def test_a_static_functions_compiler_row_scoped_by_its_file_joins_its_parser_twin():
    """The converter scopes an internal-linkage name by its file's path
    (`src/jobs.cc::DB::flush`); the parser names it `DB::flush`."""
    rows = [
        {**_scoped("p1", "DB::flush", "treesitter", 10, 20, "new"), "path": "src/jobs.cc"},
        {**_scoped("c1", "src/jobs.cc::DB::flush", "scip", 10, 10, "old"), "path": "src/jobs.cc"},
    ]

    (flush,) = _at(rows, 15, "src/jobs.cc")
    assert (flush["symbol_id"], flush["tier_ids"], flush["end_line"]) == ("c1", ["c1", "p1"], 20)


def test_a_decorated_methods_tiers_joined_by_one_id_own_the_method():
    """The parser's span of a decorated TypeScript method starts at the decorator, the
    compiler's at the name: one definition of one id at one commit, which owns its line
    rather than leaving it to nothing in a file the parser read."""
    from server.code.store.index.symbol_rank import _prefer_scip

    rows = _prefer_scip(
        [
            _ts(_fn("o", "create", "treesitter", 32, 40, "c")),
            _ts(_fn("m", "findAll", "treesitter", 9, 30, "c")),
            _ts(_fn("m", "findAll", "scip", 10, 30, "c")),
        ]
    )
    for line in (9, 20):  # the decorator's line and the body's
        (found,) = _at(rows, line, _TS)
        assert _shape([found]) == [(f"{_TS}::findAll", "scip", 9, 30, ["m"])]
