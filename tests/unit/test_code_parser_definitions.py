"""`parser_definitions` reads a long name list a slice at a time, each slice one bound
parameter under the server's form-field cap, names and qualified names in reads of
their own, and returns each definition once; `symbol_definitions` filters by the symbol
and its file before its bound, in path order, and says whether the bound cut, counting
rows as read."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app import memory_links
from server.code.domain.anchor import names_symbol, path_matches
from server.code.store import index as m
from server.core.ch_params import FIELD_BYTES
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, view

_ROW = {"qualified_name": "m::fetch_rows", "symbol_id": "s1", "path": "m.py"}


class _CH:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.params: list[dict[str, Any]] = []
        self.sql: list[str] = []
        self.rows = rows or [_ROW]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.params.append(dict(params or {}))
        self.sql.append(" ".join(sql.split()))
        return self.rows


def _repo(ch: Any) -> m.CodeRepo:
    repo = m.CodeRepo.__new__(m.CodeRepo)
    repo._ch = ch  # type: ignore[attr-defined]
    return repo


@pytest.mark.asyncio
async def test_a_long_name_list_is_read_in_slices_and_each_definition_comes_once() -> None:
    ch = _CH()
    names = [f"read_rows_from_part_{i}" for i in range(9000)]
    rows = await _repo(ch).parser_definitions("o", "ns", names=names, qualified_names=["m::f"])
    assert rows == [_ROW]
    by_name = [p for p in ch.params if p["names"]]
    assert len(by_name) > 1 and all(p["qns"] == [] for p in by_name)
    assert sorted(n for p in by_name for n in p["names"]) == sorted(names)
    assert all(len(repr(p["names"])) < 2 * FIELD_BYTES for p in by_name)
    assert [p["qns"] for p in ch.params if not p["names"]] == [["m::f"]]


@pytest.mark.asyncio
async def test_the_symbol_and_its_file_filter_before_the_bound() -> None:
    """Fails when the bound is spent before the read keeps the rows that name the symbol in
    the file asked (the definitions of a common bare name, such as `total`, sorting
    first would fill it), the read binds the mention unread as `anchor.names_symbol` reads
    it, cuts in another order than the caller's, or reads no row past the bound to tell a
    cut. `test_the_statement_keeps_what_names_symbol_and_path_matches_keep` runs the
    statement."""
    ch = _CH()
    rows, cut = await _repo(ch).symbol_definitions(
        "o", "ns", "Invoice::total", file="src/billing/invoice.py", limit=9
    )
    assert (rows, cut) == ([_ROW], False)
    (params,) = ch.params
    assert {k: params[k] for k in ("qn", "name", "suffix", "file", "limit")} == {
        "qn": "Invoice::total",
        "name": "total",
        "suffix": ".Invoice.total",
        "file": "src/billing/invoice.py",
        "limit": 10,
    }
    where, bound = ch.sql[0].split("ORDER BY")
    assert "{suffix:String}" in where and "{file:String}" in where
    assert bound.strip() == "path, qualified_name LIMIT {limit:UInt32}"


# (path, qualified name) of each definition of `total` the index holds: 210 of other
# classes, sorting before those that `Invoice.total` names
_TOTALS = [(f"src/a/m{i:03d}.py", f"a.m{i:03d}::Other::total") for i in range(210)] + [
    ("src/b/mine.py", "b.mine::MyInvoice::total"),
    ("src/billing/__init__.py", "billing.__init__::Invoice::total"),
    ("src/z/invoice.py", "z.invoice::Invoice::total"),
]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    ("mention", "file"),
    [
        ("Invoice.total", ""),
        ("Invoice::total", ""),
        ("billing.Invoice.total", ""),  # the package's spelling of an `__init__.py` name
        ("voice.total", ""),
        ("Invoice.total", "src/z/invoice.py"),
        ("total", "invoice.py"),
        ("total", "checkout/src/z/invoice.py"),
        ("total", ""),
    ],
)
async def test_the_statement_keeps_what_names_symbol_and_path_matches_keep(
    mention: str, file: str
) -> None:
    """Fails when the statement keeps another set of definitions than
    `anchor.names_symbol` and `anchor.path_matches` would of the whole index, in
    another order, or spends its bound of 200 on definitions of `total` that do not name
    the symbol (`src/z/invoice.py` sorts after 210 of them)."""
    values = ", ".join(
        f"('o', 'ns', 'treesitter', '{q}', 's{i}', 'total', '{p}')"
        for i, (p, q) in enumerate(_TOTALS)
    )
    ch = LocalCH(
        ddl("code_symbols"),
        ddl("code_symbol_names"),
        view("code_symbol_names_mv"),
        "INSERT INTO loom.code_symbols "
        f"(org, namespace, tier, qualified_name, symbol_id, name, path) VALUES {values}",
    )
    rows, cut = await _repo(ch).symbol_definitions("o", "ns", mention, file=file, limit=200)
    named = [
        (p, q)
        for p, q in sorted(_TOTALS)
        if names_symbol(mention, q, p) and (not file or path_matches(p, file))
    ]
    assert [(r["path"], r["qualified_name"]) for r in rows] == named[:200]
    assert cut == (len(named) > 200)


def _symbol(path: str, symbol_id: str) -> dict[str, Any]:
    return {"qualified_name": "billing.Invoice.total", "symbol_id": symbol_id, "path": path}


@pytest.mark.asyncio
async def test_a_cut_is_told_by_the_rows_read_before_overloads_collapse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read the bound cut is not told because two of its rows are one
    definition (a property and its setter, overloads), when a read that fit is told as
    cut, or when more than `limit` rows of a read are kept."""
    overloads = [_symbol("a.py", "get"), _symbol("a.py", "set"), _symbol("b.py", "s")]
    monkeypatch.setattr(memory_links, "CodeRepo", lambda: _repo(_CH(overloads)))
    defs, cut = await memory_links.symbol_definitions("o", "ns", "total", file="", limit=2)
    assert cut and [d.path for d in defs] == ["a.py"]
    defs, cut = await memory_links.symbol_definitions("o", "ns", "total", file="", limit=3)
    assert not cut and [d.path for d in defs] == ["a.py", "b.py"]
