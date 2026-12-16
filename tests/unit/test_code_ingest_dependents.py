"""A changed file re-resolves the files that name it.

CH-free but for the owed record's versions, read back from clickhouse-local. The derivation of a commit's dependents set, the closure repair of
declined sites, the per-commit cap + pending queue, the edges-only ingest
path and the worker/reconcile wiring are each driven through stub repos.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from server.code.app.index import dependents as d
from server.code.app.index import ingest, ingest_parse
from server.code.app.index.denylist import Denylist
from server.code.store.index import CodeRepo
from server.core.ch import sequential_reads_active
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.code_fixtures import repo_config

SHA = "c" * 40


def _miss(
    name: str,
    path: str,
    line: int = 5,
    *,
    call_text: str = "",
    disposition: str = "unresolved",
    frm: str = "from1",
) -> dict[str, Any]:
    return {
        "callee_name": name,
        "path": path,
        "line": line,
        "from_symbol_id": frm,
        "from_qualified_name": f"{path}::caller",
        "call_text": call_text or name,
        "disposition": disposition,
        "candidates": 0,
        "indexed_commit": "a" * 40,
        "created_at": None,
        "max_version": 1,
        "live_tombstoned_at": None,
        "org": "o",
        "namespace": "n",
    }


def _edge(path: str, to: str, conf: float = 0.6, kind: str = "calls") -> dict[str, Any]:
    return {
        "tier": "treesitter",
        "edge_kind": kind,
        "to_symbol_id": to,
        "from_symbol_id": "f",
        "path": path,
        "line": 3,
        "to_qualified_name": "q",
        "confidence": conf,
    }


class _Stats:
    def __init__(self, added=(), removed=(), ids=(), path=""):
        self.path = path
        self.symbol_names_added = list(added)
        self.symbol_names_removed = list(removed)
        self.symbols_tombstoned_ids = list(ids)


# ---- pure derivation --------------------------------------------------------


def test_commit_delta_gathers_names_and_ids_and_tolerates_none() -> None:
    delta = d.CommitDelta.from_stats(
        [_Stats(added=["foo", "", "bar"]), None, _Stats(removed=["baz"], ids=["s1", ""])],
        {"src/a.cpp"},
    )
    assert delta.names_added == {"foo", "bar"} and delta.names_removed == {"baz"}
    assert delta.symbols_tombstoned == {"s1"} and delta.touched_paths == {"src/a.cpp"}
    assert not delta.empty and d.CommitDelta(touched_paths={"x"}).empty


def test_plan_closure_repair_applies_rule_three_exactly() -> None:
    table = {
        "foo": [("idF", "DB::foo", "function")],
        "bar": [("idB1", "A::bar", "function"), ("idB2", "B::bar", "function")],
        "qux": [("idQ1", "X::qux", "function"), ("idQ2", "Y::qux", "function")],
    }
    misses = [
        _miss("foo", "src/1.cpp"),  # one def -> binds
        _miss("bar", "src/2.cpp"),  # two defs -> stays declined
        _miss("qux", "src/3.cpp", call_text="X::qux"),  # qualification pins one
        _miss("foo", "src/4.cpp", disposition="ambiguous"),  # not unresolved: untouched
        _miss("zap", "src/5.cpp"),  # not added this commit
    ]
    resolvable, targets, left = d.plan_closure_repair(misses, table, {"foo", "bar", "qux"})
    assert [(m["path"], t["symbol_id"]) for m, t in zip(resolvable, targets, strict=True)] == [
        ("src/1.cpp", "idF"),
        ("src/3.cpp", "idQ1"),
    ]
    assert left == 1  # bar


def test_derive_dependents_unions_sources_keeps_touched_paths_and_sorts() -> None:
    """A touched path whose own live miss or edge depends on the
    delta is a dependent (same-commit ordering — the caller was derived
    before its definer landed)."""
    delta = d.CommitDelta(touched_paths={"src/t.cpp", "src/i.cpp"})
    paths, by = d.derive_dependents(
        delta,
        miss_paths=["src/z.cpp", "src/t.cpp", "src/a.cpp"],
        tombstoned_edge_paths=["src/m.cpp", "src/a.cpp"],
        ambiguous_edge_paths=["src/q.cpp"],
    )
    assert paths == ["src/a.cpp", "src/m.cpp", "src/q.cpp", "src/t.cpp", "src/z.cpp"]
    assert by == {"a_declined_sites": 3, "b_tombstoned_targets": 2, "d_now_ambiguous": 1}
    assert d.split_by_cap(paths, 3) == (paths[:3], paths[3:])
    assert d.split_by_cap(paths, 0) == ([], paths)


# ---- per-commit run against a stub repo --------------------------------------


class _Repo:
    def __init__(self, *, misses=None, table=None, edges_to=None):
        self.misses = misses or []
        self.table = table or {}
        self.edges_to = edges_to or {}
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.state: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.symbols: dict[str, list[dict[str, Any]]] = {}

    async def live_symbols_for_paths(self, org, ns, paths, tier):
        return {p: list(self.symbols.get(p, [])) for p in paths}

    async def live_call_misses_for_names(self, org, ns, names, *, limit=2000):
        self.calls.append(("misses", list(names), limit))
        return [m for m in self.misses if m["callee_name"] in names][:limit]

    async def name_candidates(self, org, ns, names):
        self.calls.append(("names", list(names)))
        return {n: self.table[n] for n in names if n in self.table}

    async def live_edges_to_symbols(
        self, org, ns, ids, *, tier="treesitter", edge_kinds=None, max_confidence=None, limit=5000
    ):
        self.calls.append(("edges_to", list(ids), tuple(edge_kinds or ()), max_confidence))
        return [
            r
            for i in ids
            for r in self.edges_to.get(i, [])
            if (max_confidence is None or r["confidence"] <= max_confidence)
            and (edge_kinds is None or r["edge_kind"] in edge_kinds)
        ]

    async def insert_rows(self, table, rows):
        self.inserts.append((table, rows))

    async def all_state(self, org, ns):
        return self.state

    async def set_state(self, org, ns, key, value, detail=""):
        self.state[key] = {"value": value, "detail": detail}

    rewrite_state = set_state

    def rows(self, table: str) -> list[dict[str, Any]]:
        return [r for t, rows in self.inserts if t == table for r in rows]


def _owed(repo: _Repo) -> dict[str, Any]:
    row = repo.state.get(d.OWED_KEY) or {}
    return dict(json.loads(str(row.get("detail") or "{}")).get("paths") or {})


def _fakes(missing: set[str] | None = None):
    seen: list[tuple[str, dict[str, Any]]] = []

    async def show_file(git_dir, sha, path, max_bytes=0):
        return None if path in (missing or set()) else b"int x;"

    class _S:
        skipped = False
        edges_new, edges_tombstoned, misses_new, misses_tombstoned = 2, 1, 0, 1

    async def ingest_file(repo, org, ns, *, path, source, commit_sha, **kw):
        seen.append((path, kw))
        if path == "src/boom.cpp":
            raise ValueError("parse")
        return _S()

    return seen, show_file, ingest_file


def _run(repo, delta, **over):
    seen, show_file, ingest_file = _fakes(over.pop("missing", None))
    kw = dict(
        delta=delta,
        commit_sha=SHA,
        git_dir="/git",
        show_file=show_file,
        ingest_file=ingest_file,
        embedding_model="m",
        dependents_enabled=True,
        closure_enabled=True,
        max_files=200,
        pending_max=5000,
        closure_max_names=500,
        closure_max_sites=2000,
    )
    kw.update(over)
    return asyncio.run(d.run_for_commit(repo, "o", "n", **kw)), seen


def test_disabled_or_empty_delta_does_nothing() -> None:
    repo = _Repo()
    (c, deps), seen = _run(repo, d.CommitDelta(touched_paths={"a"}))
    assert (c, deps, seen, repo.calls) == (None, None, [], [])
    (c, deps), seen = _run(
        repo, d.CommitDelta(names_added={"foo"}), dependents_enabled=False, closure_enabled=False
    )
    assert (c, deps, seen, repo.calls) == (None, None, [], [])


def test_closure_repair_binds_unique_names_and_batches_one_insert_per_table() -> None:
    repo = _Repo(
        misses=[
            _miss("foo", "src/1.cpp", 7),
            _miss("foo", "src/2.cpp", 9),
            _miss("bar", "src/3.cpp"),
        ],
        table={
            "foo": [("idF", "DB::foo", "function")],
            "bar": [("b1", "A::bar", "function"), ("b2", "B::bar", "function")],
        },
    )
    delta = d.CommitDelta(touched_paths={"src/def.cpp"}, names_added={"foo", "bar"})
    (closure, deps), seen = _run(repo, delta)

    assert closure.names == 2 and closure.names_unique == 1 and closure.sites_read == 3
    assert closure.resolved == 2 and closure.left_declined == 1
    edges = repo.rows("code_edges")
    assert [
        (e["path"], e["line"], e["to_symbol_id"], e["confidence"], e["indexed_commit"])
        for e in edges
    ] == [("src/1.cpp", 7, "idF", 0.6, SHA), ("src/2.cpp", 9, "idF", 0.6, SHA)]
    assert all(e["tier"] == "treesitter" and e["edge_kind"] == "calls" for e in edges)
    tombs = repo.rows("code_call_sites_unresolved")
    assert [(t["path"], t["line"]) for t in tombs] == [("src/1.cpp", 7), ("src/2.cpp", 9)]
    assert all(t["tombstoned_at"] is not None and t["callee_name"] == "foo" for t in tombs)
    # exactly one insert per table for the whole commit
    assert [t for t, _ in repo.inserts] == ["code_edges", "code_call_sites_unresolved"]

    # the bound sites are NOT re-extracted; bar's declined site (now
    # ambiguous, count stale) and bar's two now-ambiguous targets are
    assert sorted(p for p, _ in seen) == ["src/3.cpp"]
    assert deps.by_source["a_declined_sites"] == 1 and deps.reingested == 1
    assert all(kw["edges_only"] is True and kw["embedder"] is None for _, kw in seen)
    assert deps.edges_new == 2 and deps.edges_tombstoned == 1 and deps.misses_tombstoned == 1


def test_dependents_follow_tombstoned_targets_and_ambiguous_names() -> None:
    repo = _Repo(
        table={"dup": [("d1", "A::dup", "function"), ("d2", "B::dup", "function")]},
        edges_to={
            "gone": [
                _edge("src/caller.cpp", "gone", 0.6),
                _edge("src/def.cpp", "gone", 1.0),
                _edge("src/kid.cpp", "gone", 0.9, kind="inherits"),
            ],
            "d1": [_edge("src/amb.cpp", "d1", 0.6), _edge("src/local.cpp", "d1", 1.0)],
        },
    )
    delta = d.CommitDelta(
        touched_paths={"src/def.cpp", "src/Common/h.h"},
        names_added={"dup"},
        symbols_tombstoned={"gone"},
    )
    (closure, deps), seen = _run(repo, delta, closure_enabled=False)
    assert closure is None
    # src/def.cpp is touched AND holds a live edge into the id it tombstoned:
    # re-derived in the same commit
    assert deps.by_source == {
        "a_declined_sites": 0,
        "b_tombstoned_targets": 3,
        "d_now_ambiguous": 1,
    }
    assert sorted(p for p, _ in seen) == [
        "src/amb.cpp",
        "src/caller.cpp",
        "src/def.cpp",
        "src/kid.cpp",
    ]
    # (b) any grade, every dependent edge kind; (d) only the repo-wide grade
    kinds = {c[2]: c[3] for c in repo.calls if c[0] == "edges_to"}
    assert kinds[("calls", "inherits", "fixture_use", "reads", "uses_type")] is None
    assert kinds[("calls",)] == 0.65
    assert not repo.state, "nothing queued under the cap"


def test_python_type_module_change_repairs_reader_without_symbol_tombstone() -> None:
    from server.code.domain.extract.treesitter import file_symbol_id

    provider = "src/pkg/provider.py"
    reader = "src/pkg/reader.py"
    provider_id = file_symbol_id(provider)
    repo = _Repo(edges_to={provider_id: [_edge(reader, provider_id, 1.0, kind="uses_type")]})
    delta = d.CommitDelta(touched_paths={provider})
    (closure, deps), seen = _run(repo, delta, closure_enabled=False)
    assert delta.empty and closure is None and deps.reingested == 1
    assert [path for path, _ in seen] == [reader]


def test_cap_queues_overflow_merges_and_bounds_the_pending_queue() -> None:
    misses = [_miss("foo", f"src/{i:02d}.cpp") for i in range(6)]
    repo = _Repo(misses=misses, table={})
    repo.state[d.PENDING_KEY] = {
        "value": "1",
        "detail": json.dumps({"paths": ["src/zz.cpp"], "dropped_total": 2}),
    }
    delta = d.CommitDelta(touched_paths=set(), names_removed={"foo"})
    (closure, deps), seen = _run(repo, delta, max_files=2, pending_max=4, closure_enabled=False)
    assert [p for p, _ in seen] == ["src/00.cpp", "src/01.cpp"], "deterministic head"
    assert deps.candidates == 6 and deps.reingested == 2
    detail = json.loads(repo.state[d.PENDING_KEY]["detail"])
    assert detail["paths"] == ["src/02.cpp", "src/03.cpp", "src/04.cpp", "src/05.cpp"]
    assert repo.state[d.PENDING_KEY]["value"] == "4"
    assert deps.queued == 4 and deps.pending_total == 4 and deps.dropped == 1
    assert detail["dropped_total"] == 3 and detail["head"] == SHA[:12]


def test_reextract_skips_missing_paths_and_counts_failures() -> None:
    repo = _Repo()
    seen, show_file, ingest_file = _fakes(missing={"src/gone.cpp"})
    res = asyncio.run(
        d.reextract_paths(
            repo,
            "o",
            "n",
            ["src/a.cpp", "src/gone.cpp", "src/boom.cpp"],
            commit_sha=SHA,
            git_dir="/g",
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
        )
    )
    assert (res.reingested, res.skipped, res.errors) == (1, 1, 1)


def test_drain_pending_respects_budget_and_writes_the_rest_back() -> None:
    repo = _Repo()
    repo.state[d.PENDING_KEY] = {
        "value": "3",
        "detail": json.dumps(
            {"paths": ["src/a.cpp", "src/b.cpp", "src/c.cpp"], "dropped_total": 1}
        ),
    }
    seen, show_file, ingest_file = _fakes()
    res = asyncio.run(
        d.drain_pending(
            repo,
            "o",
            "n",
            head=SHA,
            git_dir="/g",
            budget=2,
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
        )
    )
    assert [p for p, _ in seen] == ["src/a.cpp", "src/b.cpp"]
    assert (res.files, res.remaining) == (2, 1)
    detail = json.loads(repo.state[d.PENDING_KEY]["detail"])
    assert detail["paths"] == ["src/c.cpp"] and detail["dropped_total"] == 1

    res0 = asyncio.run(
        d.drain_pending(
            repo,
            "o",
            "n",
            head=SHA,
            git_dir="/g",
            budget=0,
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
        )
    )
    assert res0.files == 0 and res0.remaining == 1


def test_reader_repairs_defer_ready_work_at_the_pass_budget(monkeypatch) -> None:
    import time

    started: list[str] = []
    now = 0.0
    monkeypatch.setattr(d, "time", SimpleNamespace(monotonic=lambda: now, time=time.time))
    monkeypatch.setattr(settings, "code_ingest_dependents_concurrency", 1)
    _, show_file, _ = _fakes()

    async def ingest_file(*_args, path, **_kwargs):
        nonlocal now
        started.append(path)
        now += 1
        return SimpleNamespace()

    result = asyncio.run(
        d.reextract_paths(
            _Repo(),
            "o",
            "n",
            ["a.py", "b.py", "c.py"],
            commit_sha=SHA,
            git_dir="/g",
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
            stop_after=0.5,
        )
    )
    assert started == ["a.py"]
    assert result.reingested == 1 and result.retry_paths == ["b.py", "c.py"]


def test_pending_repairs_keep_policy_and_retry_transient_errors() -> None:
    repo = _Repo()
    path = "contrib/pkg/reader.py"
    rules = Denylist(builtin=True, include_contrib=True)
    _, show_file, _ = _fakes()
    seen: list[str] = []

    async def load_rules():
        return rules

    async def ingest_file(*_args, path, denylist, **_kwargs):
        assert denylist is rules and not rules.refusal(path, b"x = 1")
        seen.append(path)
        if len(seen) == 1:
            raise ConnectionError("transient write failure")
        return SimpleNamespace()

    async def replay():
        await d.write_pending(repo, "o", "n", [path], head=SHA)
        options = dict(
            head=SHA,
            git_dir="/g",
            budget=1,
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
            load_rules=load_rules,
        )
        first = await d.drain_pending(repo, "o", "n", **options)
        assert first.errors == 1 and first.remaining == 1
        second = await d.drain_pending(repo, "o", "n", **options)
        assert second.files == 1 and not second.remaining

    asyncio.run(replay())
    assert seen == [path, path]


# ---- ingest_file(edges_only=True) ------------------------------------------------


class _IngestRepo:
    def __init__(self, existing_edges=None, table=None):
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.reads: list[str] = []
        self.existing_edges = existing_edges or []
        self.table = table or {}

    async def live_chunk_index_for_path(self, *_):
        self.reads.append("chunks")
        return []

    async def chunks_full_by_ids(self, *_):
        return []

    async def live_symbols_for_path(self, *_):
        self.reads.append("symbols")
        return []

    async def live_edges_for_path(self, *_):
        self.reads.append("edges")
        return list(self.existing_edges)

    async def live_call_misses_for_path(self, *_):
        self.reads.append("misses")
        return []

    async def name_candidates(self, org, ns, names):
        return {n: self.table[n] for n in names if n in self.table}

    async def insert_rows(self, table, rows):
        self.inserts.append((table, rows))


_SRC = b"int f() { return 1; }\nint g() { return f() + h(); }\n"


class _GuardsRepo(_IngestRepo):
    """`_IngestRepo` with the caller-guard read, so the guard stage runs to its end."""

    async def live_call_guards_for_path(self, *_):
        return []


def _wide_cpp(funcs: int) -> bytes:
    """`funcs` guarded calls to one in-file target: a parse big enough that its walks
    are worth keeping off the loop."""
    out = [b"int target() { return 1; }\n"]
    for i in range(funcs):
        out.append(b"int f%d(int a) {\n  if (a) { return target(); }\n  return 0;\n}\n" % i)
    return b"".join(out)


def _nested_c_source(depth: int) -> bytes:
    """`depth` nested `if` blocks around one call: a parse whose tree nests deeper
    than the default recursion limit, as a generated table's initializer does."""
    return (
        b"int target() { return 1; }\nint caller() {\n"
        + b"if (a) {\n" * depth
        + b"return target();\n"
        + b"}\n" * depth
        + b"}\n"
    )


@pytest.mark.asyncio
async def test_edges_only_touches_edges_and_misses_but_never_chunks_symbols_or_the_file_row() -> (
    None
):
    repo = _IngestRepo(table={"h": [("idH", "DB::h", "function")]})
    stats = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
        edges_only=True,
    )
    assert stats.edges_only and not stats.skipped
    assert set(repo.reads) == {"edges", "misses"}
    assert sorted(t for t, _ in repo.inserts) == ["code_call_sites_unresolved", "code_edges"]
    edges = [r for t, rows in repo.inserts if t == "code_edges" for r in rows]
    assert {(e["to_qualified_name"], e["confidence"]) for e in edges} == {
        ("f", 1.0),
        ("DB::h", 0.6),
    }
    assert stats.edges_new == 2 and stats.misses_new == 0


@pytest.mark.asyncio
async def test_edges_only_keeps_unchanged_edges_and_retires_the_stale_miss() -> None:
    """The dependents case itself: the site for `h` was declined at the last
    full ingest; `h` now has one definition. Re-extraction adds the edge and
    tombstones nothing else — `f`'s edge already exists under the same key."""
    from server.code.domain.extract.treesitter import parse_cpp

    pf = parse_cpp("src/a.cpp", _SRC)
    ids = {s.name: s.id for s in pf.symbols}
    existing = [
        {
            "tier": "treesitter",
            "edge_kind": "calls",
            "from_symbol_id": ids["g"],
            "to_symbol_id": ids["f"],
            "path": "src/a.cpp",
            "line": 2,
            "from_qualified_name": "g",
            "to_qualified_name": "f",
            "confidence": 1.0,
            "indexed_commit": "a" * 40,
            "created_at": None,
        }
    ]
    repo = _IngestRepo(existing_edges=existing, table={"h": [("idH", "DB::h", "function")]})

    async def misses(*_):
        return [_miss("h", "src/a.cpp", 2, frm=ids["g"])]

    repo.live_call_misses_for_path = misses  # type: ignore[method-assign]
    stats = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
        edges_only=True,
    )
    assert stats.edges_new == 1 and stats.edges_tombstoned == 0
    assert stats.misses_new == 0 and stats.misses_tombstoned == 1
    new_edge = [r for t, rows in repo.inserts if t == "code_edges" for r in rows]
    assert [(e["to_symbol_id"], e["confidence"], e["indexed_commit"]) for e in new_edge] == [
        ("idH", 0.6, SHA)
    ]


@pytest.mark.asyncio
async def test_edges_only_refreshes_a_stale_verdict_under_the_same_site_key() -> None:
    """The site key is (callee, path, line, from); the
    verdict is not part of it. `h` was declined `unresolved` when it had no
    definition; two definitions appeared elsewhere, so the site is now
    `ambiguous` with 2 candidates. Re-extraction must rewrite the row (same
    key, newer version — no tombstone, no new key), and an unchanged verdict
    must write nothing."""
    from server.code.domain.extract.treesitter import parse_cpp

    pf = parse_cpp("src/a.cpp", _SRC)
    ids = {s.name: s.id for s in pf.symbols}
    two = {"h": [("idH1", "A::h", "function"), ("idH2", "B::h", "function")]}
    existing = [
        {
            "tier": "treesitter",
            "edge_kind": "calls",
            "from_symbol_id": ids["g"],
            "to_symbol_id": ids["f"],
            "path": "src/a.cpp",
            "line": 2,
            "from_qualified_name": "g",
            "to_qualified_name": "f",
            "confidence": 1.0,
            "indexed_commit": "a" * 40,
            "created_at": None,
        }
    ]
    repo = _IngestRepo(existing_edges=existing, table=two)
    stale = _miss("h", "src/a.cpp", 2, frm=ids["g"])  # disposition unresolved, candidates 0

    async def misses(*_):
        return [dict(stale)]

    repo.live_call_misses_for_path = misses  # type: ignore[method-assign]
    stats = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
        edges_only=True,
    )
    assert stats.edges_new == 0 and stats.edges_tombstoned == 0
    assert stats.misses_new == 0 and stats.misses_tombstoned == 0
    assert stats.misses_refreshed == 1
    rows = [r for t, rows in repo.inserts if t == "code_call_sites_unresolved" for r in rows]
    assert len(rows) == 1
    (row,) = rows
    assert (row["callee_name"], row["path"], row["line"], row["from_symbol_id"]) == (
        "h",
        "src/a.cpp",
        2,
        ids["g"],
    )
    assert row["disposition"] == "ambiguous" and row["candidates"] == 2
    assert row["indexed_commit"] == SHA and row["tombstoned_at"] is None
    assert row["version"] > stale["max_version"]

    # same verdict as stored -> nothing written for the site
    repo2 = _IngestRepo(existing_edges=existing, table=two)
    current = dict(stale, disposition="ambiguous", candidates=2)

    async def misses2(*_):
        return [current]

    repo2.live_call_misses_for_path = misses2  # type: ignore[method-assign]
    stats2 = await ingest.ingest_file(
        repo2,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
        edges_only=True,
    )
    assert stats2.misses_refreshed == 0 and stats2.misses_new == 0
    assert [r for t, rows in repo2.inserts if t == "code_call_sites_unresolved" for r in rows] == []


@pytest.mark.asyncio
async def test_edges_only_writes_nothing_when_the_parse_degrades(monkeypatch) -> None:
    def _boom(path, source):
        raise RuntimeError("grammar exploded")

    monkeypatch.setitem(ingest_parse._PARSERS, "cpp", _boom)
    repo = _IngestRepo()
    stats = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
        edges_only=True,
    )
    assert stats.skipped and repo.inserts == [] and repo.reads == []


@pytest.mark.asyncio
async def test_the_guard_walk_of_a_re_extraction_leaves_the_loop_running() -> None:
    """The guard derivation walks the whole parse, so it is a large file's CPU share of
    the re-extraction. The walk runs in a worker thread: it holds for a task on the
    loop, which a loop-bound walk keeps waiting out."""
    from server.code.domain.extract import call_guards

    real = call_guards.extract_call_guards
    ticked = threading.Event()
    seen: dict[str, Any] = {}
    loop = asyncio.get_running_loop()

    def _walk(pf, edges):
        seen["thread"] = threading.current_thread()
        # A callback the loop has to run before the walk may return: a walk on the
        # loop thread never lets it run, so it waits out the timeout instead.
        loop.call_soon_threadsafe(ticked.set)
        seen["loop_ran"] = ticked.wait(5)
        return real(pf, edges)

    repo = _GuardsRepo()
    with patch.object(call_guards, "extract_call_guards", _walk):
        stats = await ingest.ingest_file(
            repo,
            "o",
            "n",
            path="src/w.cpp",
            source=_wide_cpp(300),
            commit_sha=SHA,
            embedding_model="m",
            embedder=None,
            edges_only=True,
        )
    assert seen["loop_ran"], "the guard walk held the event loop"
    assert seen["thread"] is not threading.main_thread()
    assert stats.edges_new == 300


@pytest.mark.asyncio
async def test_the_guard_walk_retries_past_the_default_limit_in_its_own_thread() -> None:
    """A generated table's tree nests past the default recursion limit. The retry
    under the deeper limit reaches the worker too — the limit is the interpreter's —
    so the walk returns guard rows instead of the stage swallowing a RecursionError."""
    import sys

    from server.code.app.index import ingest_reconcile
    from server.code.app.index.ingest_stats import FileIngestStats
    from server.code.domain.extract.edges_treesitter import Edge
    from server.code.domain.extract.treesitter import parse_cpp

    depth = sys.getrecursionlimit() + 200
    pf = parse_cpp("src/n.c", _nested_c_source(depth))
    caller = next(s.id for s in pf.symbols if s.name == "caller")
    edges = [
        Edge(
            edge_kind="calls",
            from_symbol_id=caller,
            to_symbol_id="idT",
            path="src/n.c",
            line=depth + 3,
            from_qualified_name="caller",
            to_qualified_name="target",
            confidence=1.0,
        )
    ]
    repo = _GuardsRepo()
    await ingest_reconcile._maybe_write_call_guards(
        repo, "o", "n", pf, "src/n.c", SHA, edges, FileIngestStats(path="src/n.c")
    )
    rows = [r for t, rows in repo.inserts if t == "code_caller_guards" for r in rows]
    assert [(r["sites"], r["guards"]) for r in rows] == [([depth + 3], ["a"])]


@pytest.mark.asyncio
async def test_full_ingest_reports_added_and_removed_names() -> None:
    from server.code.domain.extract.treesitter import parse_cpp

    pf = parse_cpp("src/a.cpp", _SRC)
    ids = {s.name: s.id for s in pf.symbols}
    repo = _IngestRepo()

    async def symbols(*_):
        return [
            {
                "qualified_name": "old",
                "symbol_id": "idOld",
                "name": "old",
                "kind": "function",
                "start_line": 1,
                "end_line": 1,
                "signature": "",
                "path": "src/a.cpp",
                "tier": "treesitter",
                "created_at": None,
            }
        ]

    repo.live_symbols_for_path = symbols  # type: ignore[method-assign]
    stats = await ingest.ingest_file(
        repo,
        "o",
        "n",
        path="src/a.cpp",
        source=_SRC,
        commit_sha=SHA,
        embedding_model="m",
        embedder=None,
    )
    assert sorted(stats.symbol_names_added) == ["f", "g"]
    assert stats.symbol_names_removed == ["old"] and stats.symbols_tombstoned_ids == ["idOld"]
    assert ids["f"] != "idOld"


@pytest.mark.asyncio
async def test_tombstone_file_returns_what_it_retired() -> None:
    class _R(_IngestRepo):
        async def live_chunks_for_path(self, *a, **k):
            return []

        async def live_symbols_for_path(self, *_):
            return [
                {
                    "qualified_name": "DB::f",
                    "symbol_id": "idF",
                    "name": "f",
                    "kind": "function",
                    "path": "src/a.cpp",
                    "created_at": None,
                },
                {
                    "qualified_name": "DB::g",
                    "symbol_id": "idG",
                    "name": "",
                    "kind": "function",
                    "path": "src/a.cpp",
                    "created_at": None,
                },
            ]

        async def live_contracts_for_path(self, *_):
            return []

        async def live_files_for_path(self, *_):
            return []

    stats = await ingest.tombstone_file(_R(), "o", "n", path="src/a.cpp", embedding_model="m")
    assert stats.symbol_names_removed == ["f", "g"], "bare name falls back to the qualified tail"
    assert stats.symbols_tombstoned_ids == ["idF", "idG"] and stats.symbols_tombstoned == 2


# ---- worker + reconcile wiring -------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_skips_dependents_when_both_settings_are_off(monkeypatch) -> None:
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index import pass_commit as ingest_commit

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", False)
    result = ingest_budget.CodeIngestResult()
    called = []

    async def boom(*a, **k):
        called.append(1)

    with patch("server.code.app.index.dependents.run_for_commit", new=boom):
        await ingest_commit.resolve_dependents(
            object(),
            "o",
            "n",
            "/g",
            SHA,
            [_Stats(added=["x"])],
            set(),
            embedding_model="m",
            gitrepo=object(),
            ingest_file=object(),
            denylist=Denylist(),
            result=result,
        )
    assert called == [] and result.errors == []


@pytest.mark.asyncio
async def test_worker_counts_dependents_and_records_failures(monkeypatch) -> None:
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index import pass_commit as ingest_commit

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_max_files", 7)
    result = ingest_budget.CodeIngestResult()
    rules = Denylist(builtin=True, include_contrib=True)
    got: dict[str, Any] = {}

    async def fake_run(repo, org, ns, **kw):
        got.update(kw)
        return (
            d.ClosureRepairResult(resolved=3, ms=4),
            d.DependentsResult(candidates=9, reingested=7, queued=2, edges_new=5, ms=11),
        )

    class _Git:
        show_file = object()

    with patch("server.code.app.index.dependents.run_for_commit", new=fake_run):
        await ingest_commit.resolve_dependents(
            object(),
            "o",
            "n",
            "/g",
            SHA,
            [_Stats(added=["x"]), None],
            {"src/t.cpp"},
            embedding_model="m",
            gitrepo=_Git,
            ingest_file=object(),
            denylist=rules,
            result=result,
        )
    assert got["max_files"] == 7 and got["delta"].names_added == {"x"}
    assert got["denylist"] is rules
    assert got["delta"].touched_paths == {"src/t.cpp"} and got["show_file"] is _Git.show_file
    assert (
        result.closure_resolved,
        result.dependents_reingested,
        result.dependents_queued,
        result.edges_new,
    ) == (3, 7, 2, 5)
    assert result.dependents_ms == 11 and result.closure_ms == 4 and result.errors == []

    async def fail(*a, **k):
        raise RuntimeError("ch down")

    with patch("server.code.app.index.dependents.run_for_commit", new=fail):
        await ingest_commit.resolve_dependents(
            object(),
            "o",
            "n",
            "/g",
            SHA,
            [_Stats(added=["x"])],
            set(),
            embedding_model="m",
            gitrepo=_Git,
            ingest_file=object(),
            denylist=rules,
            result=result,
        )
    assert result.errors == [f"{SHA[:12]} dependents: RuntimeError: ch down"]


@pytest.mark.asyncio
async def test_reconcile_drains_the_queue_inside_the_heal_budget(monkeypatch) -> None:
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 3600)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 5)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
        )

    repo = _Repo()
    result = ingest_budget.CodeIngestResult()

    class _Found:
        stale = [f"src/{i}.cpp" for i in range(6)]
        stale_count, paths_total, commits_distinct, commits_checked = 6, 10, 3, 3
        commits_failed, truncated, took_ms = 0, False, 12
        missing: dict[str, str] = {}

    class _Healed:
        files, chunks_moved, symbols_moved, errors = 2, 0, 0, 0

    healed_paths: list[str] = []
    drain_kw: dict[str, Any] = {}

    async def find(*a, **k):
        return _Found()

    async def do_heal(repo_, cfg, head, paths, **k):
        healed_paths.extend(paths)
        return _Healed()

    async def drain(repo_, cfg, head, *, budget, embedding_model, stop_after):
        drain_kw.update(budget=budget, model=embedding_model, stop_after=stop_after)
        return d.DrainResult(files=3, remaining=4)

    class _Emb:
        model_name = "m"

    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch("server.code.app.index.reconcile.drain_dependents_pending", new=drain),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
    ):
        await w._maybe_reconcile(repo, _Cfg(), SHA, result)
    assert drain_kw == {"budget": 3, "model": "m", "stop_after": None}, "the heal keeps 2 of 5"
    assert healed_paths == ["src/0.cpp", "src/1.cpp"], "heal gets the budget the drain left"
    assert result.dependents_drained == 3
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert detail["dependents_drained"] == 3 and detail["dependents_pending"] == 4


@pytest.mark.asyncio
async def test_reconcile_resolves_the_names_its_heal_backfill_and_tombstones_changed(
    monkeypatch,
) -> None:
    """The reconcile changes the name table at the head as a commit does: the files it
    healed, backfilled and tombstoned make one delta, read from their symbol rows
    against the record taken before each write, resolved under the per-commit caps,
    its overflow counted in the reconcile's queue size; the record is cleared after."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index.reconcile import HealResult

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 5)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_max_files", 7)
    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", 11)
    monkeypatch.setattr(settings, "code_closure_repair_max_names", 9)
    monkeypatch.setattr(settings, "code_closure_repair_max_sites", 13)

    def _Cfg(*_a: Any, **_k: Any) -> Any:
        return repo_config(
            org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
        )

    def _file(path: str, **names: Any) -> Any:
        stats = _Stats(**names)
        stats.path = path  # type: ignore[attr-defined]
        return stats

    class _Found:
        stale = ["src/a.cpp"]
        stale_count, paths_total, commits_distinct, commits_checked = 1, 3, 0, 0
        commits_failed, truncated, took_ms = 0, False, 1
        missing = {"src/new.cpp": "b1"}
        gone = ["src/old.cpp"]

    async def find(*a, **k):
        return _Found()

    repo = _Repo()
    repo.symbols = {
        "src/a.cpp": [{"name": "kept", "symbol_id": "idK"}],
        "src/old.cpp": [{"name": "gone_fn", "symbol_id": "idG"}],
    }
    owed_before: list[dict[str, Any]] = []

    async def do_heal(repo_, cfg, head, paths, **k):
        owed_before.append(_owed(repo_))
        for p in paths:
            repo_.symbols[p] = [
                *repo_.symbols.get(p, []),
                {"name": f"from_{p[4:-4]}", "symbol_id": f"id_{p}"},
            ]
        return HealResult(files=len(paths), attempted=len(paths))

    async def tombstone(repo_, org, ns, *, path, embedding_model):
        repo_.symbols.pop(path, None)
        return _file(path, removed=["gone_fn"], ids=["idG"])

    got: dict[str, Any] = {}

    async def fake_run(repo_, org, ns, **kw):
        got.update(kw)
        return (
            d.ClosureRepairResult(resolved=1),
            d.DependentsResult(
                candidates=3, reingested=2, queued=1, enqueued=True, pending_total=4
            ),
        )

    class _Emb:
        model_name = "m"

    result = ingest_budget.CodeIngestResult()
    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch("server.code.app.index.ingest.tombstone_file", new=tombstone),
        patch("server.code.app.index.dependents.run_for_commit", new=fake_run),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
    ):
        await w._maybe_reconcile(repo, _Cfg(), SHA, result)

    assert owed_before[0] == {"src/a.cpp": [["kept", "idK"]]}, "recorded before the heal"
    assert owed_before[1] == {"src/a.cpp": [["kept", "idK"]], "src/new.cpp": []}
    delta = got["delta"]
    assert delta.touched_paths == {"src/a.cpp", "src/new.cpp", "src/old.cpp"}
    assert delta.names_added == {"from_a", "from_new"} and delta.names_removed == {"gone_fn"}
    assert delta.symbols_tombstoned == {"idG"} and got["commit_sha"] == SHA
    assert (
        got["max_files"],
        got["pending_max"],
        got["closure_max_names"],
        got["closure_max_sites"],
    ) == (7, 11, 9, 13), "the per-commit caps"
    assert got["embedding_model"] == "m" and got["stop_after"] is None
    assert (result.closure_resolved, result.dependents_reingested, result.dependents_queued) == (
        1,
        2,
        1,
    )
    assert result.errors == []
    detail = json.loads(repo.state["reconcile"]["detail"])
    assert detail["gone_tombstoned"] == 1 and detail["dependents_pending"] == 4
    assert _owed(repo) == {}, "the step ran: nothing is owed"


@pytest.mark.asyncio
async def test_a_reconcile_that_changed_no_name_resolves_nothing(monkeypatch) -> None:
    """A healed file whose names stayed put reads nothing more."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index.reconcile import HealResult

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)

    class _Found:
        stale = ["src/a.cpp"]
        stale_count, paths_total, commits_distinct, commits_checked = 1, 1, 0, 0
        commits_failed, truncated, took_ms = 0, False, 1
        missing: dict[str, str] = {}
        gone: list[str] = []

    async def find(*a, **k):
        return _Found()

    async def do_heal(repo_, cfg, head, paths, **k):
        out = HealResult(files=1, attempted=1)
        out.file_stats = [_Stats()]
        return out

    called: list[int] = []

    async def fake_run(*a, **k):
        called.append(1)

    class _Emb:
        model_name = "m"

    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    result = ingest_budget.CodeIngestResult()
    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch("server.code.app.index.dependents.run_for_commit", new=fake_run),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
    ):
        await w._maybe_reconcile(_Repo(), cfg, SHA, result)
    assert called == [] and result.errors == []


@pytest.mark.asyncio
async def test_a_dependents_step_that_fails_before_it_runs_is_recorded_and_keeps_the_record(
    monkeypatch, caplog
) -> None:
    """A step that fails before it reaches `run_for_commit` (the denylist read raising)
    is recorded and logged like a step that fails inside it, and the record stays for
    the next reconcile to run the step again."""
    import logging

    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index.reconcile import resolve_owed_dependents

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    repo = _Repo()
    repo.symbols = {
        "src/a.cpp": [{"name": "kept", "symbol_id": "idK"}, {"name": "added", "symbol_id": "idA"}]
    }
    owed = {"src/a.cpp": [["kept", "idK"]]}
    await d.owe(repo, "o", "n", owed)

    async def denylist_fails(*a: Any, **k: Any) -> Any:
        raise OSError("denylist read")

    ran: list[int] = []

    async def fake_run(*a: Any, **k: Any) -> Any:
        ran.append(1)

    class _Emb:
        model_name = "m"

    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    result = ingest_budget.CodeIngestResult()
    with (
        patch("server.code.app.index.denylist.load_denylist", new=denylist_fails),
        patch("server.code.app.index.dependents.run_for_commit", new=fake_run),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
        caplog.at_level(logging.WARNING, logger="loom.code_index.reconcile"),
    ):
        got = await resolve_owed_dependents(repo, cfg, SHA, owed, result=result)

    assert got is None and ran == []
    assert _owed(repo) == owed, "the record stays for the next reconcile"
    assert result.errors == [f"{SHA[:12]} dependents: OSError"], (
        "the error's kind is kept, its text only logged"
    )
    assert any("denylist read" in r.getMessage() for r in caplog.records), "logged"


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["enqueue", "drain"])
async def test_a_queue_write_keeps_a_record_made_while_it_ran(writer: str) -> None:
    """The queue's writers read the queue, re-extract or merge, and write it back whole.
    A heal that records its files in that window (`loom code reconcile --heal` beside
    the worker, or a reconcile past a stale lease) keeps its record: the queue write
    carries no copy of it to put back."""
    repo = _Repo()
    repo.state[d.PENDING_KEY] = {
        "value": "1",
        "detail": json.dumps({"paths": ["src/q.cpp"], "dropped_total": 0}),
    }
    owed = {"src/h.cpp": [["helper", "idH"]]}
    read = repo.all_state
    first = True

    async def all_state(org: str, ns: str) -> dict[str, Any]:
        nonlocal first
        state: dict[str, Any] = json.loads(json.dumps(await read(org, ns)))
        if first:
            first = False
            await d.owe(repo, org, ns, owed)  # the heal records after the writer's read
        return state

    repo.all_state = all_state  # type: ignore[method-assign]
    if writer == "enqueue":
        await d.enqueue_pending(repo, "o", "n", ["src/r.cpp"], head=SHA, pending_max=10)
    else:
        _seen, show_file, ingest_file = _fakes()
        await d.drain_pending(
            repo,
            "o",
            "n",
            head=SHA,
            git_dir="/g",
            budget=1,
            show_file=show_file,
            ingest_file=ingest_file,
            embedding_model="m",
        )
    assert _owed(repo) == owed, "the record made while the queue was written stays"


@pytest.mark.asyncio
async def test_two_heals_recording_at_once_keep_each_others_paths() -> None:
    """Each writer of the record rewrites it from what it read. Two heals of different
    paths that record at once, such as `loom code reconcile --heal` beside the worker's
    reconcile, take the record's claim in turn, so neither drops the other's path."""
    repo = _Repo()
    read = repo.all_state

    async def all_state(org: str, ns: str) -> dict[str, Any]:
        state: dict[str, Any] = json.loads(json.dumps(await read(org, ns)))
        for _ in range(3):
            await asyncio.sleep(0)  # the other heal runs here
        return state

    repo.all_state = all_state  # type: ignore[method-assign]
    await asyncio.gather(
        d.owe(repo, "o", "n", {"src/a.cpp": [["fa", "idA"]]}),
        d.owe(repo, "o", "n", {"src/b.cpp": [["fb", "idB"]]}),
    )
    assert _owed(repo) == {"src/a.cpp": [["fa", "idA"]], "src/b.cpp": [["fb", "idB"]]}


@pytest.mark.asyncio
async def test_the_record_is_read_with_sequential_consistency_under_the_claim() -> None:
    """The holder rebuilds the record from the row the previous holder wrote, which
    another replica may not have yet, so both writers read it with `own_write_reads`."""
    repo = _Repo()
    read = repo.all_state
    seen: list[bool] = []

    async def all_state(org: str, ns: str) -> dict[str, Any]:
        seen.append(sequential_reads_active())
        return await read(org, ns)

    repo.all_state = all_state  # type: ignore[method-assign]
    await d.owe(repo, "o", "n", {"src/a.cpp": [["fa", "idA"]]})
    await d.settle_owed(repo, "o", "n", {"src/a.cpp": [["fa", "idA"]]})
    assert seen == [True, True]


@pytest.mark.asyncio
async def test_two_reconciles_past_a_stale_lease_keep_each_others_record(monkeypatch) -> None:
    """Two reconciles of one namespace overlap only past a stale lease. The one that
    records second keeps the first one's paths, and the one that clears drops only
    the paths it resolved. On a path both record, the older record stays: B records
    s.cpp and writes it, then A finds it stale and records it after B's write, and
    A's clear leaves B's record for B."""
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index.reconcile import owe_dependents, resolve_owed_dependents

    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    repo = _Repo()
    repo.symbols = {
        "src/a.cpp": [{"name": "fa", "symbol_id": "idA"}],
        "src/b.cpp": [{"name": "fb", "symbol_id": "idB"}],
    }
    cfg = repo_config(org="o", namespace="n", git_dir="/git", embed_reuse_from="")
    owed_a: dict[str, Any] = {}
    owed_b: dict[str, Any] = {}
    await owe_dependents(repo, cfg, owed_a, ["src/a.cpp"])
    await owe_dependents(repo, cfg, owed_b, ["src/b.cpp"])
    assert set(_owed(repo)) == {"src/a.cpp", "src/b.cpp"}, "the second keeps the first's paths"
    repo.symbols["src/s.cpp"] = [{"name": "old", "symbol_id": "id0"}]
    await owe_dependents(repo, cfg, owed_b, ["src/s.cpp"])
    repo.symbols["src/s.cpp"] = [{"name": "new", "symbol_id": "id1"}]  # B's write lands
    await owe_dependents(repo, cfg, owed_a, ["src/s.cpp"])
    assert _owed(repo)["src/s.cpp"] == [["old", "id0"]], "the older record stays"

    async def fake_run(*a: Any, **k: Any) -> Any:
        return None, None

    class _Emb:
        model_name = "m"

    with (
        patch("server.code.app.index.dependents.run_for_commit", new=fake_run),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
    ):
        await resolve_owed_dependents(
            repo, cfg, SHA, owed_a, result=ingest_budget.CodeIngestResult()
        )
    assert _owed(repo) == {
        "src/b.cpp": [["fb", "idB"]],
        "src/s.cpp": [["old", "id0"]],
    }, "the first clears only what it ran over: s.cpp is still B's to run"

    with (
        patch("server.code.app.index.dependents.run_for_commit", new=fake_run),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
    ):
        await resolve_owed_dependents(
            repo, cfg, SHA, owed_b, result=ingest_budget.CodeIngestResult()
        )
    assert _owed(repo) == {}, "B clears its own, the shared path with them"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stale", "missing", "share", "drain_budget", "heal_budget"),
    [
        (300, 0, 0.5, 100, 100),  # more owed than the reserve: the heal keeps the reserve
        (30, 10, 0.5, 160, 40),  # fewer owed than the reserve: the heal keeps what it owes
        (0, 0, 0.5, 200, 0),  # nothing owed: the queue may take the whole budget
        (300, 0, 0.25, 150, 50),  # a smaller share reserves less
        (300, 0, 1.0, 0, 200),  # the whole budget reserved while 300 are owed
    ],
)
async def test_the_dependents_queue_never_takes_the_heals_floor(
    monkeypatch, stale: int, missing: int, share: float, drain_budget: int, heal_budget: int
) -> None:
    """A heal's own dependents overflow into `dependents_pending`, which the next
    reconcile drains ahead of its heal from the same budget. A queue as long as the
    budget would hold the heal of the stale, missing and gone paths at zero; while any
    of them is owed, the heal keeps what it owes, up to `code_reconcile_heal_reserve_share`
    of the budget, and the drain takes the rest."""
    from server.code.app.index import ingest_pass as w
    from server.code.app.index import pass_budget as ingest_budget
    from server.code.app.index import reconcile

    monkeypatch.setattr(settings, "code_reconcile_enabled", True)
    monkeypatch.setattr(settings, "code_reconcile_heal_per_pass", 200)
    monkeypatch.setattr(settings, "code_reconcile_heal_reserve_share", share)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    cfg = repo_config(
        org="o", namespace="n", git_dir="/git", embed_reuse_from="", path_prefixes=("",)
    )

    class _Found:
        def __init__(self) -> None:
            self.stale = [f"src/{i}.cpp" for i in range(stale)]
            self.stale_count = stale
            self.missing = {f"new/{i}.cpp": "b" for i in range(missing)}
            self.paths_total, self.commits_distinct, self.commits_checked = 400, 1, 1
            self.commits_failed, self.truncated, self.took_ms = 0, False, 1

    healed_paths: list[str] = []
    backfill_left: list[int] = []
    drain_budgets: list[int] = []

    async def find(*a, **k):
        return _Found()

    async def do_heal(repo_, cfg_, head, paths, **k):
        healed_paths.extend(paths)
        return reconcile.HealResult(files=len(paths), attempted=len(paths))

    async def drain(repo_, cfg_, head, *, budget, embedding_model, stop_after):
        drain_budgets.append(budget)  # a queue of 5000 fills whatever it is given
        return d.DrainResult(files=budget, remaining=5000 - budget)

    async def backfill(repo_, cfg_, head, missing_, *, limit, **k):
        backfill_left.append(limit)
        return reconcile.HealResult(files=min(limit, len(missing_))), {}

    class _Emb:
        model_name = "m"

    with (
        patch("server.code.app.index.reconcile.find_stale_paths", new=find),
        patch("server.code.app.index.reconcile.heal", new=do_heal),
        patch("server.code.app.index.reconcile.backfill_missing", new=backfill),
        patch("server.code.app.index.reconcile.drain_dependents_pending", new=drain),
        patch("server.embedding.embedder.get_embedder", new=lambda: _Emb()),
    ):
        await w._maybe_reconcile(_Repo(), cfg, SHA, ingest_budget.CodeIngestResult())

    assert drain_budgets == [drain_budget]
    assert len(healed_paths) + min(missing, max(0, backfill_left[0])) == heal_budget


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_writer_whose_clock_is_behind_keeps_the_paths_it_owes(tmp_path: Path) -> None:
    """A worker whose clock runs an hour ahead has written the record. A heal on a clock
    behind it adds a path under the claim, then a third writer settles the worker's path.
    Each write must replace the one before under FINAL, so the heal's path stays owed."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("code_index_state"))
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    worker = {
        "org": "o",
        "namespace": "n",
        "state_key": d.OWED_KEY,
        "state_value": "1",
        "detail": json.dumps({"paths": {"src/a.cpp": [["a", "id-a"]]}}),
        "updated_at": "2026-01-01 00:00:00",
        "version": time.time_ns() + 3600 * 10**9,
    }

    async def run() -> list[dict[str, Any]]:
        await ch.insert("loom.code_index_state", [worker])
        await d.owe(repo, "o", "n", {"src/b.cpp": [["b", "id-b"]]})
        seen = [await d.read_owed(repo, "o", "n")]
        await d.settle_owed(repo, "o", "n", {"src/a.cpp": [["a", "id-a"]]})
        seen.append(await d.read_owed(repo, "o", "n"))
        return seen

    both, after = asyncio.run(run())
    assert both == {"src/a.cpp": [["a", "id-a"]], "src/b.cpp": [["b", "id-b"]]}
    assert after == {"src/b.cpp": [["b", "id-b"]]}
