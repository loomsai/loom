"""Callee lists name the repository's own definitions under the compiler tier.

The compiler tier writes a `calls` edge for every reference it resolves, so the one-hop
callees of a Python method lead with `builtins::getattr` and `builtins::set::add`, names
the index holds no definition for. The parser tier writes an edge only when it binds the
call to a definition. Pinned here, on rows in the order and shape the edge read returns
for one method of a web framework's model class: the callee slice of code.search's risk
block, the precomputed row and the neighbours block each keep the compiler rows whose
target the namespace defines; rows of the parser tier pass through; a parser guess at a
call site the compiler bound to a library stays out. The edge read marks those rows and
orders them ahead of its per-function cap, so a function that calls thirty built-ins
before its one callee of the repository still names it: real SQL on clickhouse-local.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app import unit_risk as code_unit_risk
from server.code.app.own_callees import own_callees
from server.code.app.risk import CALLEES_PER_SOURCE_READ, annotate_units, reserve_for
from server.code.app.symbol.neighbours import _attach_enclosing_neighbours
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo
from tests.unit import clickhouse_local

PATH = "app/models/base.py"
SAVE = "app.models.base::Model::save"
SAVE_SCIP, SAVE_PARSER = "save-scip", "save-parser"


def _edge(to_id: str, to_name: str, line: int, *, tier: str = "scip", conf: float = 1.0) -> dict:
    return {
        "tier": tier,
        "edge_kind": "calls",
        "from_symbol_id": SAVE_SCIP if tier == "scip" else SAVE_PARSER,
        "to_symbol_id": to_id,
        "from_qualified_name": SAVE,
        "to_qualified_name": to_name,
        "path": PATH,
        "line": line,
        "confidence": conf,
    }


# The method's live `calls` rows, compiler tier first and by line, as the edge read
# orders them: eight of the eleven compiler rows go to a built-in.
EDGES = [
    _edge("b-getattr", "builtins::getattr", 664),
    _edge("b-getattr", "builtins::getattr", 681),
    _edge("b-class", "builtins::object::__class__", 684),
    _edge("own-deferred", "app.models.base::Model::get_deferred_fields", 688),
    _edge("b-add", "builtins::set::add", 701),
    _edge("b-add", "builtins::set::add", 704),
    _edge("b-difference", "builtins::frozenset::difference", 706),
    _edge("b-join", "builtins::str::join", 711),
    _edge("b-add", "builtins::set::add", 719),
    _edge("b-set-difference", "builtins::set::difference", 720),
    _edge("own-save-base", "app.models.base::Model::save_base", 724),
    _edge(
        "p-deferred",
        "app.models.base::Model::get_deferred_fields",
        688,
        tier="treesitter",
        conf=0.8,
    ),
    _edge("p-save-base", "app.models.base::Model::save_base", 724, tier="treesitter", conf=0.8),
    _edge(
        "p-cached",
        "app.models.mixins::FieldCacheMixin::delete_cached_value",
        674,
        tier="treesitter",
        conf=0.6,
    ),
]
# What the namespace defines: the compiler rows of the two methods the class holds.
DEFINED = {"own-deferred", "own-save-base"}
OWN = [
    "app.models.base::Model::get_deferred_fields",
    "app.models.base::Model::save_base",
]


def _marked(rows: list[dict]) -> list[dict]:
    """`rows` as a callee read asked for `own_first` returns them."""
    return [{**r, "own": int(r["tier"] != "scip" or r["to_symbol_id"] in DEFINED)} for r in rows]


class _Repo:
    """The reads of the three callee sites, each filtering by the keys asked for."""

    def __init__(self) -> None:
        self.callee_reads: list[bool] = []  # whether each asked for the marked order
        # The function symbols of the file as their read returns them on a namespace
        # with a compiler tier: the parser row is folded into the compiler row.
        self.symbols = [
            {
                "symbol_id": SAVE_SCIP,
                "qualified_name": SAVE,
                "name": "save",
                "signature": "()",
                "path": PATH,
                "start_line": 647,
                "end_line": 725,
                "tier": "scip",
                "kind": "function",
                "tier_ids": [SAVE_SCIP, SAVE_PARSER],
            }
        ]

    async def edges_for_symbols(
        self, org, ns, ids, *, direction, min_confidence=0.0, own_first=False, **_kw
    ):
        if direction != "callees":
            return []
        self.callee_reads.append(own_first)
        return _marked(
            [r for r in EDGES if r["from_symbol_id"] in ids and r["confidence"] >= min_confidence]
        )

    async def functions_for_paths(self, org, ns, paths, **_kw):
        return [s for s in self.symbols if s["path"] in paths]

    async def pr_churn_for(self, org, ns, paths, *, days=365):
        return {}

    async def tested_paths(self, org, ns, paths=None):
        return set()

    async def unit_risk_rows(self, org, ns, unit_ids):
        return {}

    async def chunk_units_for_paths(self, org, ns, model, paths, *, per_statement=50):
        chunk = {"chunk_id": "chunk-save", "path": PATH, "kind": "function"}
        return [{**chunk, "start_line": 647, "end_line": 725}]

    async def test_map_for(self, org, ns, paths, *, limit=30):
        return []

    async def call_misses_for_names(self, org, ns, names):
        return {}

    async def scip_covered_paths(self, org, ns, paths):
        return set(paths)


def _names(callees: list[dict[str, Any]]) -> list[str]:
    return [str(c["name"]) for c in callees]


def test_search_annotation_names_the_repositorys_callees() -> None:
    unit = CodeUnit(
        unit_id="chunk-save", path=PATH, start_line=647, end_line=725, symbol=SAVE, kind="function"
    )
    repo = _Repo()
    asyncio.run(annotate_units(repo, "o", "n", [unit], reserve_tokens=reserve_for(8)))
    assert _names(unit.callees) == OWN
    assert [c["line"] for c in unit.callees] == [688, 724], "the call sites, as before"
    assert repo.callee_reads == [True], "one callee read, marked, and no read beside it"


def test_precomputed_row_carries_the_same_slice() -> None:
    repo = _Repo()
    rows = asyncio.run(code_unit_risk.build_rows(repo, "o", "n", "m", [PATH]))
    by_unit = {r["unit_id"]: _names(code_unit_risk.parse_callees(r["callees"])) for r in rows}
    assert by_unit == {"chunk-save": OWN, SAVE_SCIP: OWN}
    assert repo.callee_reads == [True]


def test_neighbours_block_names_the_repositorys_callees() -> None:
    repo = _Repo()
    anchor = {**repo.symbols[0], "symbol": "save"}
    entries, _capped, _tokens = asyncio.run(
        _attach_enclosing_neighbours(repo, "o", "n", [anchor], repo.symbols, 5)
    )
    assert entries[0]["callees"] == OWN
    assert repo.callee_reads == [True]


def test_parser_rows_pass_through() -> None:
    parser = _marked([r for r in EDGES if r["tier"] == "treesitter"])
    assert own_callees(parser) == parser


def test_a_parser_guess_the_compiler_bound_to_a_library_stays_out() -> None:
    # One call site: the compiler resolved it to a built-in, the parser matched the
    # repository's only definition of that bare name.
    rows = [
        _edge("b-getattr", "builtins::getattr", 664),
        _edge("p-getattr", "app.utils::getattr", 664, tier="treesitter", conf=0.6),
    ]
    assert own_callees(_marked(rows)) == []


def _insert(table: str, rows: list[dict[str, Any]]) -> str:
    cols = list(rows[0])
    values = ", ".join(str(tuple(r[c] for c in cols)) for r in rows)
    return f"INSERT INTO loom.{table} ({', '.join(cols)}) VALUES {values}"


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_cap_per_function_keeps_a_callee_of_the_repository_behind_thirty_library_calls() -> (
    None
):
    # Thirty call sites to names the namespace does not define, then the one it does:
    # more rows than the annotation reads per function. The parser saw that last call
    # too, under its own ids, which have no definition row here.
    library = [_edge(f"lib-{line}", f"builtins::f{line}", line) for line in range(1, 31)]
    own = _edge("own-save-base", OWN[1], 31)
    guess = _edge("p-save-base", OWN[1], 31, tier="treesitter", conf=0.8)
    scope = {"org": "o", "namespace": "n"}
    definition = {**scope, "tier": "scip", "qualified_name": OWN[1], "symbol_id": "own-save-base"}
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("code_edges"),
        clickhouse_local.ddl("code_symbols"),
        clickhouse_local.ddl("code_symbol_ids"),
        clickhouse_local.view("code_symbol_ids_mv"),
        _insert("code_edges", [{**scope, **r} for r in [*library, own, guess]]),
        _insert("code_symbols", [definition]),
    )

    def read(**kw: Any) -> list[dict[str, Any]]:
        return asyncio.run(
            CodeRepo(ch).edges_for_symbols(
                "o",
                "n",
                [SAVE_SCIP, SAVE_PARSER],
                direction="callees",
                limit=500,
                per_match=CALLEES_PER_SOURCE_READ,
                **kw,
            )
        )

    compiler = [r for r in read() if r["tier"] == "scip"]
    assert [r["line"] for r in compiler] == list(range(1, CALLEES_PER_SOURCE_READ + 1))
    marked = read(own_first=True)
    assert [(r["tier"], r["line"], r["own"]) for r in marked[:2]] == [
        ("scip", 31, 1),
        ("scip", 1, 0),
    ]
    assert len(marked) == CALLEES_PER_SOURCE_READ + 1
    assert (marked[-1]["tier"], marked[-1]["own"]) == ("treesitter", 1), "a parser edge, unread"
    assert [(r["tier"], r["to_qualified_name"]) for r in own_callees(marked)] == [("scip", OWN[1])]
