"""A one-member TypeScript delta keeps the `calls` edges a full pass writes into
the arrow-function constants of members it did not index.

The converter reads definition kinds from the index it converts; a delta that
indexed only member `a` holds no definition of `f`, an arrow const of member
`b`, so it cannot tell `f` from a plain const. It lists the edge apart, in the
file's `held_edges`, and the apply moves it into the file's edges when the
stored compiler-tier row of the target is a function. A server that does not know
`held_edges` ignores the list and writes no edge, as it did before."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from server.code.app.index import scip_delta as sd
from server.code.store import index as store

_HARNESS = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness"
_CONVERTER = _HARNESS / "scip_to_delta.py"

_A = "scip-typescript npm a 1.0.0 "
_B = "scip-typescript npm b 1.0.0 "
_F = _B + "src/`index.ts`/f."
_G = _A + "src/`index.ts`/g."
_RUN = _A + "src/`index.ts`/run."

_A_SRC = """import { f } from "../../b/src/index.js";
export const g = () => 2;
export const run = () => {
  f();
  g();
};
"""
_B_SRC = "export const f = () => 1;\n"


def _pb() -> Any:
    spec = importlib.util.spec_from_file_location("scip_pb2", _HARNESS / "vendor" / "scip_pb2.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("scip_pb2", mod)
    spec.loader.exec_module(mod)
    return sys.modules["scip_pb2"]


def _checkout(root: Path) -> None:
    """The synthetic repository: two packages, `a` calling an arrow const of `b`."""
    (root / "package.json").write_text('{"name": "syn", "private": true}')
    for name, src in (("a", _A_SRC), ("b", _B_SRC)):
        (root / name / "src").mkdir(parents=True)
        (root / name / "package.json").write_text(f'{{"name": "{name}", "version": "1.0.0"}}')
        (root / name / "src" / "index.ts").write_text(src)


def _occ(doc: Any, symbol: str, rng: list[int], enclosing: list[int] | None = None) -> None:
    occ = doc.occurrences.add()
    occ.symbol = symbol
    occ.range.extend(rng)
    if enclosing:
        occ.symbol_roles = _pb().SymbolRole.Definition
        occ.enclosing_range.extend(enclosing)


def _index(root: Path, name: str, *, members: str) -> Path:
    """What scip-typescript writes for member `a` alone (`a`) or for both members."""
    index = _pb().Index()
    index.metadata.project_root = root.as_uri()
    doc = index.documents.add()
    doc.relative_path = "a/src/index.ts"
    _occ(doc, _F, [0, 9, 10])  # the import
    _occ(doc, _G, [1, 13, 14], [1, 13, 1, 25])
    _occ(doc, _RUN, [2, 13, 16], [2, 13, 5, 1])
    _occ(doc, _F, [3, 2, 3])
    _occ(doc, _G, [4, 2, 3])
    if members == "ab":
        doc = index.documents.add()
        doc.relative_path = "b/src/index.ts"
        _occ(doc, _F, [0, 13, 14], [0, 13, 0, 25])
    out = root / name
    out.write_bytes(index.SerializeToString())
    return out


def _convert(root: Path, index: Path, *extra: str) -> dict[str, Any]:
    out = root / f"{index.stem}.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(_CONVERTER),
            "--index",
            str(index),
            "--commit",
            "h" * 40,
            "--source-root",
            str(root),
            *extra,
            "--dry-run",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(out.read_text())


def _full(root: Path) -> dict[str, Any]:
    return _convert(root, _index(root, "full.scip", members="ab"), "--full")


def _delta(root: Path) -> dict[str, Any]:
    changed = root / "changed.txt"
    changed.write_text("a/src/index.ts\n")
    return _convert(
        root,
        _index(root, "delta.scip", members="a"),
        "--base",
        "b" * 40,
        "--changed-files",
        str(changed),
    )


def _edges(delta: dict[str, Any], path: str = "a/src/index.ts") -> list[dict[str, Any]]:
    (entry,) = [f for f in delta["files"] if f["path"] == path]
    return entry["edges"]


def _pairs(edges: list[dict[str, Any]]) -> set[tuple[str, str, str]]:
    return {
        (e["edge_kind"], e["from_qualified_name"], e["to_qualified_name"].rsplit(".", 1)[-1])
        for e in edges
    }


def test_a_full_pass_writes_the_edges_into_both_arrow_consts(tmp_path: Path) -> None:
    _checkout(tmp_path)
    edges = _edges(_full(tmp_path))
    assert _pairs(edges) == {
        ("calls", "a.src.index::run", "index::f"),
        ("calls", "a.src.index::run", "index::g"),
    }
    (entry,) = [f for f in _full(tmp_path)["files"] if f["path"] == "a/src/index.ts"]
    assert "held_edges" not in entry


def test_a_one_member_delta_holds_the_edge_into_a_member_it_did_not_index(tmp_path: Path) -> None:
    _checkout(tmp_path)
    delta = _delta(tmp_path)
    # `edges` is what main writes: `g`, defined in the delta's index
    assert _pairs(_edges(delta)) == {("calls", "a.src.index::run", "index::g")}
    (entry,) = [f for f in delta["files"] if f["path"] == "a/src/index.ts"]
    (held,) = entry["held_edges"]
    assert (held["edge_kind"], held["to_qualified_name"]) == ("calls", "b.src.index::f")
    assert "target_unresolved" not in held


class _Cfg:
    path_prefixes: tuple[str, ...] = ()


class _Repo:
    """A store that holds the kinds it was given for the delta's unresolved targets."""

    supports_round_reads = True

    def __init__(self, kinds: dict[str, str]) -> None:
        self.kinds = kinds  # qualified name -> stored compiler-tier kind
        self.edge_rows: list[dict[str, Any]] = []
        self.key_reads: list[list[tuple[str, str]]] = []

    async def live_symbols_for_paths(self, org, ns, paths, tier):
        return {}

    async def live_edges_for_paths(self, org, ns, paths, tier):
        return {}

    async def chunk_spans_for_paths(self, org, ns, paths):
        return {}

    async def scip_kinds_for_keys(self, org, ns, keys):
        self.key_reads.append(list(keys))
        return {(q, s): self.kinds[q] for q, s in keys if q in self.kinds}

    async def insert_rows(self, table, rows):
        if table == "code_edges":
            self.edge_rows.extend(rows)

    async def set_state(self, *a: Any, **k: Any) -> None:
        return None

    async def scip_stale_marks(self, org: str, ns: str, tier: str) -> set[str]:
        return set()


def _applied(delta: dict[str, Any], kinds: dict[str, str]) -> tuple[_Repo, sd.ScipApplyStats]:
    repo = _Repo(kinds)
    with patch("server.code.domain.index.repos.repo_for_namespace", return_value=_Cfg()):
        stats = asyncio.run(
            sd.apply_delta(  # type: ignore[arg-type]
                repo, "o", "n", sd.ScipDelta.model_validate(delta), tier="typescript"
            )
        )
    return repo, stats


def _written(repo: _Repo) -> set[tuple[str, str, str, int]]:
    return {
        (r["edge_kind"], r["from_qualified_name"], r["to_qualified_name"], int(r["line"]))
        for r in repo.edge_rows
    }


def test_a_one_member_delta_writes_the_edges_a_full_pass_writes(tmp_path: Path) -> None:
    """The synthetic repository: the full pass and the one-member delta give `a` the
    same edges once the store holds `f` as a function."""
    _checkout(tmp_path)
    full_repo, _ = _applied(_full(tmp_path), {})
    delta_repo, stats = _applied(_delta(tmp_path), {"b.src.index::f": "function"})
    assert len(_written(full_repo)) == 2
    assert _written(delta_repo) == _written(full_repo)
    assert stats.edges_dropped_unresolved == 0
    # only the held edge's target is looked up
    assert [len(keys) for keys in delta_repo.key_reads] == [1]
    assert full_repo.key_reads == []


@pytest.mark.parametrize("kinds", [{"b.src.index::f": "const"}, {}])
def test_a_held_edge_into_a_const_or_an_unknown_symbol_is_dropped(
    tmp_path: Path, kinds: dict[str, str]
) -> None:
    _checkout(tmp_path)
    repo, stats = _applied(_delta(tmp_path), kinds)
    assert {to for _k, _f, to, _l in _written(repo)} == {"a.src.index::g"}
    assert stats.edges_dropped_unresolved == 1


def test_a_server_that_ignores_held_edges_writes_the_edges_main_writes(tmp_path: Path) -> None:
    """A previous-build server validates the file without `held_edges` (Pydantic drops an
    unknown key), so it writes `g` only, whatever the store holds for `f`."""
    _checkout(tmp_path)
    delta = _delta(tmp_path)
    assert any(f.get("held_edges") for f in delta["files"])
    for f in delta["files"]:
        f.pop("held_edges", None)
    repo, stats = _applied(delta, {"b.src.index::f": "function"})
    assert {to for _k, _f, to, _l in _written(repo)} == {"a.src.index::g"}
    assert repo.key_reads == [] and stats.edges_dropped_unresolved == 0


class _CH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.statements.append((" ".join(sql.split()), params or {}))
        keys = {tuple(k) for k in (params or {})["keys"]}
        return [r for r in self.rows if (r["qualified_name"], r["symbol_id"]) in keys]


@pytest.mark.asyncio
async def test_the_store_reads_the_compiler_tier_kinds_by_full_key() -> None:
    ch = _CH(
        [
            {"qualified_name": "b::f", "symbol_id": "s1", "kind": "function"},
            {"qualified_name": "b::c", "symbol_id": "s2", "kind": "const"},
        ]
    )
    repo = store.CodeRepo.__new__(store.CodeRepo)
    repo._ch = ch  # type: ignore[attr-defined]
    got = await repo.scip_kinds_for_keys("o", "n", [("b::f", "s1"), ("b::c", "s2"), ("b::x", "s3")])
    assert got == {("b::f", "s1"): "function", ("b::c", "s2"): "const"}
    (sql, _params) = ch.statements[0]
    assert "FROM loom.code_symbols FINAL" in sql
    assert "tier = 'scip'" in sql and "tombstoned_at IS NULL" in sql
    assert await repo.scip_kinds_for_keys("o", "n", []) == {}
    assert len(ch.statements) == 1


def test_held_edges_dedupe_without_comparing_against_every_kept_edge(monkeypatch) -> None:
    """A file with thousands of references keeps its held edges linear: the identity
    is tracked in a set, not found by comparing each edge with the list so far."""
    spec = importlib.util.spec_from_file_location("scip_to_delta_under_test", _CONVERTER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    compared = [0]

    class _Counted(dict):
        def __eq__(self, other: object) -> bool:
            compared[0] += 1
            return dict.__eq__(self, other)

    make = mod._edge
    monkeypatch.setattr(mod, "_edge", lambda *a: _Counted(make(*a)))
    monkeypatch.setattr(mod, "_parse_symbol", lambda symbol: ("b::f", "const", ""))
    held = [("calls", n, 0, _F) for n in range(1, 51)] + [("calls", 1, 0, _F)]
    edges = mod._held_edges(held, lambda line, col: ("a::run", "()"))
    assert [e["line"] for e in edges] == list(range(1, 51))
    assert compared[0] == 0
