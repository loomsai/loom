"""The backfill's edge pass resolves the files below a class whose bases it wrote once
more, so a subclass resolved before its base's `inherits` edge landed does not keep its
`super()` calls unbound: the same commit gives the same call graph whatever order the
pass ran its files in."""

from __future__ import annotations

import asyncio
import types
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from server.cli import code_backfill
from server.code.store.index import CodeRepo, version_now
from server.code.store.index import edges as edge_store
from server.core.ch import sequential_reads_active
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

# (file, class, base) a file declares; a class whose ancestors reach `Func` calls into it
CLASSES = [
    ("lookups.py", "Transform", "Func"),
    ("lookups.py", "Lower", "Transform"),  # a subclass in the rewritten class's own file
    ("functions/upper.py", "Upper", "Lower"),  # below it, in another file
    ("functions/math.py", "Round", "Transform"),
    ("functions/math.py", "Half", "Round"),  # beside its base, whose base is the rewritten class
    ("functions/sub.py", "Floor", "Round"),
    ("functions/sub.py", "Window", "Frame"),
    ("functions/stub.pyi", "Trunc", "Floor"),  # a stub parses as Python; three levels down
    ("functions/window.py", "RowNumber", "Window"),
    ("aggregates.py", "Aggregate", "Func"),
    ("functions/stats.py", "StdDev", "Aggregate"),
    ("unrelated.py", "Other", "Base"),
    ("outside.py", "Ceil", "Transform"),  # indexed, and left out of this pass
]
# the pass's files, each subclass's before its base's
PATHS = [
    "expressions.py",
    "functions/math.py",
    "functions/stats.py",
    "functions/stub.pyi",
    "functions/sub.py",
    "functions/upper.py",
    "functions/window.py",
    "aggregates.py",
    "lookups.py",
    "unrelated.py",
]


class _Store:
    """The namespace's edges with their versions, read as `CodeRepo` reads them."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def write(self, kind: str, frm: str, to: str, path: str) -> None:
        if not self.has(kind, frm, to):
            self.rows.append(
                {
                    "edge_kind": kind,
                    "from_symbol_id": frm,
                    "to_symbol_id": to,
                    "path": path,
                    "version": version_now(),
                }
            )

    def has(self, kind: str, frm: str, to: str) -> bool:
        return any(
            (r["edge_kind"], r["from_symbol_id"], r["to_symbol_id"]) == (kind, frm, to)
            for r in self.rows
        )

    def calls_func(self, cls: str) -> bool:
        return self.has("calls", f"{cls}.as_sqlite", "Func.get_source_expressions")

    async def inherits_written_since(
        self, org: str, ns: str, since: int, *, after: str = ""
    ) -> list[tuple[str, str]]:
        assert sequential_reads_active()  # right after other connections' inserts
        found = {
            (r["from_symbol_id"], r["path"])
            for r in self.rows
            if r["edge_kind"] == "inherits" and r["version"] >= since
        }
        return sorted(c for c in found if c[0] > after)[: edge_store.INHERITS_WRITTEN_PAGE]

    async def live_paths_for_lang(self, org: str, ns: str, lang: str) -> list[str]:
        assert lang == "python"
        return sorted({path for path, _c, _b in CLASSES} | {"expressions.py"})

    async def edges_for_symbols(
        self,
        org: str,
        ns: str,
        ids: list[str],
        *,
        direction: str,
        edge_kinds: list[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        assert (direction, edge_kinds) == ("callers", ["inherits"])
        assert sequential_reads_active()
        return [r for r in self.rows if r["edge_kind"] in edge_kinds and r["to_symbol_id"] in ids]


def _ancestors(store: _Store, path: str, cls: str) -> list[str]:
    """A class's own base, then the three levels a file's hierarchy read climbs: a class
    `path` declares from its parse, another file's from its rows."""
    parsed = {c: b for p, c, b in CLASSES if p == path}
    out = []
    for _ in range(4):
        bases = (
            [parsed[cls]]
            if cls in parsed
            else [
                r["to_symbol_id"]
                for r in store.rows
                if r["edge_kind"] == "inherits" and r["from_symbol_id"] == cls
            ]
        )
        if not bases:
            break
        cls = bases[0]
        out.append(cls)
    return out


def _indexed(*unbound: str) -> _Store:
    """The index phase's rows: every hierarchy bound but the `unbound` classes', whose
    base's file was indexed after theirs."""
    store = _Store()
    for path, cls, base in CLASSES:
        if cls not in unbound:
            store.write("inherits", cls, base, path)
    return store


def _resolver(
    store: _Store, run: Any, resolved: list[tuple[str, bool]], fails: str = ""
) -> Callable[[list[str]], Awaitable[str]]:
    """An edges-only resolution of each file against the store as it stands; `fails`
    fails in the pass, not when resolved again."""

    async def edge_batch(paths: list[str]) -> str:
        for path in paths:
            again = sequential_reads_active()
            resolved.append((path, again))
            if path == fails and not again:
                run.edges["errors"] += 1
                continue
            for cls, base in [(c, b) for p, c, b in CLASSES if p == path]:
                store.write("inherits", cls, base, path)
                if "Func" in _ancestors(store, path, cls)[1:]:
                    store.write("calls", f"{cls}.as_sqlite", "Func.get_source_expressions", path)
            run.edges["files"] += 1
        return ""

    return edge_batch


def _run(store: _Store) -> Any:
    return types.SimpleNamespace(repo=store, org="o", ns="n", edges=code_backfill.edge_counters())


@pytest.mark.asyncio
async def test_a_subclass_resolved_before_its_base_edge_is_resolved_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(edge_store, "INHERITS_WRITTEN_PAGE", 1)  # one class a page
    store = _indexed("Transform", "Aggregate")  # expressions.py's `Func` came last
    run = _run(store)
    resolved: list[tuple[str, bool]] = []
    run.edge_batch = _resolver(store, run, resolved)

    second = await code_backfill._second_edge_pass(run, PATHS, None, size=10)

    for cls in ("Round", "Half", "Floor", "Trunc", "Lower", "Upper", "StdDev"):
        assert store.calls_func(cls), cls
    # one more round over the pass's files below Transform and Aggregate, each read
    # sequentially after other connections' writes, and none after it; lookups.py takes
    # Transform's bases from its own parse, not from Transform's rows, so only the file
    # below Lower is resolved again
    assert resolved == [
        *((p, False) for p in PATHS),
        ("functions/math.py", True),
        ("functions/stats.py", True),
        ("functions/stub.pyi", True),
        ("functions/sub.py", True),
        ("functions/upper.py", True),
    ]
    assert not store.calls_func("Ceil")
    assert second["files"] == len(PATHS)  # a file resolved again counts once in the pass


@pytest.mark.asyncio
async def test_a_file_the_pass_failed_writes_its_bases_and_its_subclasses_follow() -> None:
    """A file below Transform failed in the pass. Its round-1 resolution writes Window's
    bases for the first time, so round 2 resolves Window's subclass's file."""
    store = _indexed("Transform", "Window")
    run = _run(store)
    resolved: list[tuple[str, bool]] = []
    run.edge_batch = _resolver(store, run, resolved, fails="functions/sub.py")

    second = await code_backfill._second_edge_pass(run, PATHS, None, size=10)

    again = [p for p, sequential in resolved if sequential]
    assert again == [
        "functions/math.py",
        "functions/stub.pyi",
        "functions/sub.py",
        "functions/upper.py",
        "functions/window.py",  # round 2: below Window, written in round 1
    ]
    assert store.has("inherits", "Window", "Frame")
    assert second["errors"] == 1  # the pass's failure


@pytest.mark.asyncio
async def test_a_file_that_fails_when_resolved_again_is_counted_with_the_pass(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The second resolution's errors and the rows its failed writes left out join the
    pass's, so the run reports them and the pass stays owed; its line is printed even
    when every file it resolved again failed."""
    store = _indexed("Transform")
    run = _run(store)
    resolve = _resolver(store, run, [])

    async def edge_batch(paths: list[str]) -> str:
        if not sequential_reads_active():
            return await resolve(paths)
        for _path in paths:  # the second resolution: every file fails
            run.edges["errors"] += 1
            code_backfill.count_unwritten(run.edges, {"code_edges": 2})
        return code_backfill.write_failed(run.edges)

    run.edge_batch = edge_batch

    second = await code_backfill._second_edge_pass(run, PATHS, None, size=10)

    # math.py, stub.pyi, sub.py and upper.py are below Transform in another file
    assert (second["files"], second["errors"]) == (len(PATHS), 4)
    assert code_backfill.unwritten(second) == {"code_edges": 8}
    assert code_backfill.write_failed(second)
    out = capsys.readouterr().out
    assert "files resolved again: files=0 edges=+0 errors=4" in out


@pytest.mark.asyncio
async def test_the_second_resolution_stops_after_its_rounds_while_another_writer_adds_bases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each round asks again from its own stamp; while another writer keeps adding
    `inherits` rows below the pass's classes, the rounds stop at `_REBIND_ROUNDS`."""
    store = _indexed()
    rounds: list[list[str]] = []

    async def edge_batch(paths: list[str]) -> str:
        rounds.append(paths)
        # another writer on the namespace rewrites Round's bases in this round
        row = {"edge_kind": "inherits", "from_symbol_id": "Round", "to_symbol_id": "Transform"}
        store.rows.append({**row, "path": "functions/math.py", "version": version_now()})
        return ""

    run = _run(store)
    run.edge_batch = edge_batch
    monkeypatch.setattr(code_backfill, "_REBIND_ROUNDS", 2)

    await code_backfill._rebind_subclasses(run, None, set(PATHS), 0, size=10)

    assert len(rounds) == 2


@pytest.mark.asyncio
async def test_a_pass_with_no_python_file_reads_no_edges() -> None:
    """The listing of the namespace's Python paths is the only read."""

    class _NoEdges(_Store):
        async def inherits_written_since(self, *a: Any, **k: Any) -> list[tuple[str, str]]:
            raise AssertionError("read the edges")

    run = _run(_NoEdges())

    again = await code_backfill._rebind_subclasses(run, None, {"docs/a.md"}, 0, size=10)

    assert again == code_backfill.edge_counters()


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")
def test_the_classes_whose_bases_were_written_since_a_version_page_in_id_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One row a class, from `since` on (a tombstone is a write too), of the parser
    tier's `inherits` edges in one namespace."""
    ch = KeptCH(tmp_path, ddl("code_edges"))
    rows = [
        # (namespace, tier, kind, from, to, path, version, tombstoned)
        ("n", "treesitter", "inherits", "A", "Base", "a.py", 5, False),  # at `since`
        ("n", "treesitter", "inherits", "A", "Mixin", "a.py", 7, False),  # one row a class
        ("n", "treesitter", "inherits", "B", "Base", "b.py", 4, False),  # before `since`
        ("n", "treesitter", "inherits", "C", "Base", "c.py", 9, True),  # a tombstone
        ("n", "scip", "inherits", "D", "Base", "d.py", 9, False),
        ("n", "treesitter", "calls", "E", "Base", "e.py", 9, False),
        ("other", "treesitter", "inherits", "F", "Base", "f.py", 9, False),
    ]
    for ns, tier, kind, frm, to, path, version, gone in rows:
        asyncio.run(
            ch.execute(
                "INSERT INTO loom.code_edges (org, namespace, tier, edge_kind, from_symbol_id, "
                "to_symbol_id, path, version, tombstoned_at) SELECT 'o', {ns:String}, "
                "{tier:String}, {kind:String}, {frm:String}, {to:String}, {path:String}, "
                "{version:UInt64}, if({gone:Bool}, now(), NULL)",
                {"ns": ns, "tier": tier, "kind": kind, "frm": frm, "to": to, "path": path}
                | {"version": version, "gone": gone},
            )
        )
    repo = CodeRepo(ch)  # type: ignore[arg-type]

    assert asyncio.run(repo.inherits_written_since("o", "n", 5)) == [("A", "a.py"), ("C", "c.py")]
    assert asyncio.run(repo.inherits_written_since("o", "n", 5, after="A")) == [("C", "c.py")]
    monkeypatch.setattr(edge_store, "INHERITS_WRITTEN_PAGE", 1)
    assert asyncio.run(repo.inherits_written_since("o", "n", 5)) == [("A", "a.py")]
