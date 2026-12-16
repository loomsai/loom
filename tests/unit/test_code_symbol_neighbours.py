"""The neighbours block on code.symbol's own definitions —
distinct qualified names as anchors, both tiers' ids joined, off by default,
fail-open."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from server.code.app.symbol import symbol as h

ROWS = [
    {
        "symbol_id": "a",
        "qualified_name": "DB::Foo::bar",
        "name": "bar",
        "path": "src/Foo.cpp",
        "kind": "function",
        "tier": "treesitter",
    },
    {
        "symbol_id": "a2",
        "qualified_name": "DB::Foo::bar",
        "name": "bar",
        "path": "src/Foo.cpp",
        "kind": "function",
        "tier": "scip",
    },
    {
        "symbol_id": "c",
        "qualified_name": "DB::baz",
        "name": "baz",
        "path": "src/Other.cpp",
        "kind": "function",
        "tier": "scip",
    },
]


def _run(*, neighbours=None, k=5, fail=False):
    seen: list[Any] = []

    async def fake_attach(repo, org, ns, anchors, function_rows, kk):
        seen.append((anchors, function_rows, kk))
        if fail:
            raise RuntimeError("edges down")
        return (
            [{"qualified_name": a["qualified_name"], "callers": ["X"]} for a in anchors],
            False,
            77,
        )

    inp = SimpleNamespace(neighbours=neighbours, neighbour_k=k, name="bar")
    with patch.object(h, "_attach_enclosing_neighbours", new=fake_attach):
        out = asyncio.run(h._symbol_neighbours(object(), "o", "n", ROWS, inp))
    return out, seen


def test_definitions_are_the_anchors_distinct_by_name_rows_joined() -> None:
    (entries, tokens), seen = _run(neighbours=True, k=3)
    anchors, rows, k = seen[0]
    assert [a["qualified_name"] for a in anchors] == ["DB::Foo::bar", "DB::baz"]
    assert anchors[0]["symbol_id"] == "a" and rows is ROWS and k == 3
    assert [e["qualified_name"] for e in entries] == ["DB::Foo::bar", "DB::baz"] and tokens == 77


def test_off_unless_the_request_sets_them() -> None:
    assert _run() == (([], 0), [])
    assert _run(neighbours=False) == (([], 0), [])


def test_fail_open() -> None:
    assert _run(neighbours=True, fail=True)[0] == ([], 0)


def test_an_anchor_matches_the_ids_its_row_joined_or_was_lent() -> None:
    """A `path:line` answers one row per definition: a twin keeps the parser id in
    `tier_ids`, an overload row its file's compiler ids in `overload_ids`. The edges of
    those ids are the anchor's."""
    from server.code.app.symbol.neighbours import _attach_enclosing_neighbours

    rows = [
        {**ROWS[0], "symbol_id": "a2", "tier": "scip", "tier_ids": ["a2", "a"]},
        {**ROWS[2], "tier": "treesitter", "symbol_id": "c0", "overload_ids": ["c"]},
    ]
    anchors = [
        {"symbol_id": r["symbol_id"], "qualified_name": r["qualified_name"], "symbol": r["name"]}
        | {"path": r["path"], "kind": "function"}
        for r in rows
    ]

    class _Repo:
        async def edges_for_symbols(self, org, ns, ids, *, direction, edge_kinds=None, **kw):
            if direction != "callers":
                return []
            to = {"a": "DB::Foo::bar", "c": "DB::baz"}
            return [
                {
                    "edge_kind": "calls",
                    "from_symbol_id": f"u{sid}",
                    "to_symbol_id": sid,
                    "path": "src/Use.cpp",
                    "line": 1,
                    "tier": "treesitter" if sid == "a" else "scip",
                    "confidence": 1.0,
                    "from_qualified_name": f"DB::use_{sid}",
                    "to_qualified_name": to[sid],
                }
                for sid in ids
                if sid in to
            ]

        async def test_map_for(self, org, ns, paths, *, limit=30):
            return []

        async def call_misses_for_names(self, org, ns, names):
            return {}

    entries, _capped, _tokens = asyncio.run(
        _attach_enclosing_neighbours(_Repo(), "o", "n", anchors, rows, 5)
    )
    assert [(e["qualified_name"], e["callers"]) for e in entries] == [
        ("DB::Foo::bar", ["DB::use_a"]),
        ("DB::baz", ["DB::use_c"]),
    ]
