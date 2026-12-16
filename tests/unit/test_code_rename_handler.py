"""`code.rename_plan` end to end over a real git mirror and real tree-sitter, with the
index reads faked: the checks before any read, the refusals, the per-commit cache and its
graph stamp, the parse deadline, paging and rendering, and the reply size on every page."""

from __future__ import annotations

import asyncio
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_rename import CodeRenamePlanInput, CodeRenamePlanOutput
from server.code.app import commit_cache
from server.code.app.rename import build as build_mod
from server.code.app.rename import handler as handler_mod
from server.code.app.rename import index_reads, parse_pool
from server.code.app.rename import reply as reply_mod
from server.code.domain.extract.lang_typescript_imports import BARREL_CONFIDENCE
from server.code.domain.extract.treesitter import file_symbol_id
from server.code.domain.git_blob import blob_sha
from server.code.domain.rename import assemble, limits
from server.code.domain.rename.index_facts import Def, Family
from server.code.domain.rename.plan import Edit, FilePlan, Plan, TargetInfo
from server.code.domain.units import MCP_REPLY_MAX_CHARS, reply_chars
from server.core.errors import LoomServerError, NotFoundError, OverloadedError, ValidationError
from server.observability import invocation

# the real census and family reads over `FakeRepo`; the `world` fixture fakes them
_DEFS_NAMED = index_reads.defs_named
_FAMILY = index_reads.family
_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_NOSYSTEM": "1",
    "PATH": os.environ["PATH"],
}

FILES = {
    "pkg/__init__.py": b'from .models import Foo\n\n__all__ = ["Foo"]\n',
    "pkg/models.py": (
        b"class Foo:\n"
        b"    def save(self):\n"
        b"        return self.size()\n"
        b"\n"
        b"    def size(self):\n"
        b"        return 1\n"
        b"\n"
        b"\n"
        b"def make():\n"
        b"    return Foo()\n"
    ),
    "app/use.py": (
        b"from pkg.models import Foo\n\n\ndef run():\n    # Foo is built here\n    return Foo()\n"
    ),
    "README.md": b"Foo is the model.\n",
}


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, env={**_ENV, "HOME": str(cwd)}
    )
    assert done.returncode == 0, done.stderr.decode()
    return done.stdout.decode()


def _commit(root: Path, files: dict[str, bytes]) -> str:
    for path, data in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    _git(root, "add", "--", *files)
    _git(root, "commit", "-qm", "fixture")
    return _git(root, "rev-parse", "HEAD").strip()


def _row(qualified: str, kind: str, path: str, line: int, end: int) -> dict[str, Any]:
    return {
        "symbol_id": f"id:{qualified}",
        "qualified_name": qualified,
        "kind": kind,
        "path": path,
        "start_line": line,
        "end_line": end,
        "tier": "treesitter",
    }


ROWS = {
    "Foo": [_row("pkg.models::Foo", "class", "pkg/models.py", 1, 6)],
    "save": [_row("pkg.models::Foo::save", "method", "pkg/models.py", 2, 3)],
    "size": [_row("pkg.models::Foo::size", "method", "pkg/models.py", 5, 6)],
    "make": [_row("pkg.models::make", "function", "pkg/models.py", 9, 10)],
}


class World:
    """The fakes of one test: the mirror, the index rows, the trace rows, the spies."""

    def __init__(self, root: Path) -> None:
        self.root = root
        _git(root, "init", "-q")
        self.head = _commit(root, FILES)
        self.git_dir = str(root / ".git")
        self.rows = dict(ROWS)
        self.files = dict(FILES)
        self.indexed: dict[str, str] = {p: blob_sha(d) for p, d in FILES.items()}
        self.state_value = self.head
        self.stamp_detail = ""
        self.traces: list[dict[str, Any]] = []
        self.greps = 0
        self.l2: dict[tuple[str, str, str, str], str] = {}
        self.moved_during_build = False
        self.state_reads = 0
        self.next_states: list[str] = []  # git_head reads that answer before state_value
        self.includes = {
            "pkg/__init__.py": frozenset({"pkg/models.py"}),
            "app/use.py": frozenset({"pkg/models.py"}),
        }

    def commit(self, files: dict[str, bytes]) -> str:
        self.files.update(files)
        self.head = _commit(self.root, files)
        return self.head


class FakeRepo:
    world: World

    async def get_state(self, org: str, ns: str, key: str) -> str:
        assert key == "git_head"
        w = self.world
        return w.next_states.pop(0) if w.next_states else w.state_value

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        w = self.world
        w.state_reads += 1
        if w.moved_during_build and w.state_reads > 1:
            w.stamp_detail = "moved"
        return {"git_head": {"value": w.state_value, "detail": w.stamp_detail}}

    async def file_rows_for_paths(self, org: str, ns: str, paths: list[str]) -> dict[str, Any]:
        return {p: {"blob_sha": self.world.indexed[p]} for p in paths if p in self.world.indexed}

    async def scip_stale_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set()

    async def live_path_set(self, org: str, ns: str) -> set[str]:
        return set(self.world.indexed)

    async def symbols_by_name(
        self, org: str, ns: str, name: str, *, limit: int
    ) -> list[dict[str, Any]]:
        return self.world.rows.get(name, [])[:limit]

    async def grep_files(self, *args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        return [], 0

    async def live_call_misses_for_names(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    async def commit_cache_row(self, org: str, ns: str, key: str, *, commit: str) -> str | None:
        return self.world.l2.get((org, ns, key, commit))

    async def insert_commit_cache_row(
        self, org: str, ns: str, key: str, *, commit: str, kind: str, payload: str
    ) -> None:
        self.world.l2[(org, ns, key, commit)] = payload


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(tmp_path)
    FakeRepo.world = w
    # the repository entry: its denylist refuses `vendor/`
    cfg = SimpleNamespace(
        git_dir=w.git_dir,
        path_prefixes=(),
        ignore_file="",
        label="fixture",
        exclude=("vendor/",),
        include_contrib=False,
        include_contrib_paths=(),
        exclude_generated=False,
        embed_exclude=(),
    )

    async def history_dir(cfg: Any, **_: Any) -> tuple[str, str]:
        return w.git_dir, ""

    async def holds(cfg: Any, want: str, **_: Any) -> bool:
        return True

    async def target_rows(req: Any, *, name: str, symbol_id: str) -> list[dict[str, Any]]:
        if symbol_id:
            rows = [r for rs in w.rows.values() for r in rs if r["symbol_id"] == symbol_id]
        elif ":" in name and name.rpartition(":")[2].isdigit():
            path, _, line = name.rpartition(":")
            rows = [
                r
                for rs in w.rows.values()
                for r in rs
                if r["path"] == path and r["start_line"] == int(line)
            ]
        else:
            rows = list(w.rows.get(name, []))
        if not rows:
            raise NotFoundError(f"symbol not found: {name or symbol_id}")
        return rows

    async def defs_named(repo: Any, org: str, ns: str, name: str) -> tuple[tuple[Def, ...], bool]:
        return tuple(index_reads.def_of(r) for r in w.rows.get(name, [])), False

    async def qualified_rows(repo: Any, org: str, ns: str, qualified: str) -> list[dict[str, Any]]:
        rows = (r for rs in w.rows.values() for r in rs if r["qualified_name"] == qualified)
        return list({r["symbol_id"]: r for r in rows}.values())

    async def use_edges(*args: Any, **kwargs: Any) -> tuple[dict[Any, Any], tuple[str, ...]]:
        return {}, ()

    async def family(*args: Any, **kwargs: Any) -> None:
        return None

    async def includes(repo: Any, org: str, ns: str, paths: Any) -> dict[str, frozenset[str]]:
        return {p: w.includes[p] for p in paths if p in w.includes}

    async def importers(repo: Any, org: str, ns: str, paths: Any) -> tuple[frozenset[str], bool]:
        return frozenset(p for p, inc in w.includes.items() if inc.intersection(paths)), False

    real_grep = build_mod.gitrepo.grep_paths

    async def grep_paths(*args: Any, **kwargs: Any) -> list[str]:
        w.greps += 1
        return await real_grep(*args, **kwargs)

    def traced(**row: Any) -> None:
        w.traces.append(row)

    for mod in (build_mod, reply_mod):
        monkeypatch.setattr(mod, "repo_for_namespace", lambda org, ns: cfg)
        monkeypatch.setattr(mod, "history_dir", history_dir)
    monkeypatch.setattr(build_mod, "holds", holds)
    monkeypatch.setattr(build_mod, "_target_rows", target_rows)
    monkeypatch.setattr(build_mod.gitrepo, "grep_paths", grep_paths)
    monkeypatch.setattr(index_reads, "defs_named", defs_named)
    monkeypatch.setattr(index_reads, "qualified_rows", qualified_rows)
    monkeypatch.setattr(index_reads, "use_edges", use_edges)
    monkeypatch.setattr(index_reads, "family", family)
    monkeypatch.setattr(index_reads, "includes", includes)
    monkeypatch.setattr(index_reads, "importers", importers)
    monkeypatch.setattr(handler_mod, "CodeRepo", FakeRepo)
    monkeypatch.setattr(commit_cache, "CodeRepo", FakeRepo)
    monkeypatch.setattr(handler_mod, "schedule_code_trace", traced)
    return w


def _call(**kwargs: Any) -> CodeRenamePlanOutput:
    body = {"org": "o", "namespace": "n", "new_name": "Account", **kwargs}
    return asyncio.run(handler_mod.handle_code_rename_plan(CodeRenamePlanInput(**body)))


def _apply(w: World, diff: str) -> None:
    done = subprocess.run(
        ["git", "apply", "--check", "-"],
        cwd=w.root,
        input=diff.encode(),
        capture_output=True,
        env={**_ENV, "HOME": str(w.root)},
    )
    assert done.returncode == 0, done.stderr.decode()


def _add(w: World, files: dict[str, bytes], *, indexed: bool = True) -> None:
    """Commit `files` as the new indexed head; the index holds them unless not `indexed`."""
    w.state_value = w.commit(files)
    if indexed:
        w.indexed.update({p: blob_sha(d) for p, d in files.items()})


def test_a_module_rename_is_complete_and_applies(world: World) -> None:
    out = _call(name="Foo")
    assert out.verdict == "complete" and out.epistemic == "exact", out.causes
    assert out.as_of == world.head and out.target is not None
    assert out.target.scope == "module" and out.target.site == "pkg/models.py:1"
    assert [f.path for f in out.files] == ["app/use.py", "pkg/__init__.py", "pkg/models.py"]
    assert out.edits_count == 6 and out.unresolved == [] and out.next_offset is None
    assert "+class Account:" in out.diff and "+from pkg.models import Account" in out.diff
    assert "# Foo is built here" in out.diff  # a comment is a mention, never an edit
    _apply(world, out.diff)
    assert out.mentions_count == 2 and out.mentions == []
    assert out.causes == ["mentions_unlisted"] and set(out.next_steps) == {"mentions_unlisted"}
    assert out.patch_command.startswith("loom rename-plan Foo Account --org o --namespace n")
    assert out.local_check and world.head in out.local_check
    assert reply_chars(out.model_dump(mode="json")) <= MCP_REPLY_MAX_CHARS
    (row,) = world.traces
    assert row["op"] == "code.rename_plan" and row["route"] == "rename_plan"
    assert row["query"] == "Foo -> Account" and row["verdict"] == "complete"
    assert row["args"] == {
        "new_name": "Account",
        "include_mentions": False,
        "changed_paths": 0,
        "offset": 0,
    }
    assert row["returned_paths"] == [f.path for f in out.files] and not row["abstain"]


def test_mentions_are_listed_on_request(world: World) -> None:
    out = _call(name="Foo", include_mentions=True)
    assert out.mentions == ["README.md:1:Foo is the model.", "app/use.py:5:# Foo is built here"]
    assert "mentions_unlisted" not in out.causes


def test_a_second_call_is_cached_and_runs_no_grep(world: World) -> None:
    first = _call(name="Foo")
    greps = world.greps
    second = _call(name="Foo")
    assert second == first.model_copy(update={"trace_run_id": second.trace_run_id})
    assert world.greps == greps
    assert [t["route"] for t in world.traces] == ["rename_plan", "rename_plan_cached"]


def test_the_symbol_id_and_the_name_share_one_cached_plan(world: World) -> None:
    _call(name="Foo")
    _call(symbol_id="id:pkg.models::Foo")
    assert [t["route"] for t in world.traces] == ["rename_plan", "rename_plan_cached"]


def test_a_call_that_waits_on_another_calls_build_is_traced_as_a_build(world: World) -> None:
    async def both() -> None:
        body = CodeRenamePlanInput(org="o", namespace="n", name="Foo", new_name="Account")
        await asyncio.gather(*(handler_mod.handle_code_rename_plan(body) for _ in range(2)))

    asyncio.run(both())
    assert world.greps == 1, "the second call joined the first call's build"
    assert [t["route"] for t in world.traces] == ["rename_plan", "rename_plan"]


def test_a_moved_graph_stamp_stores_nothing(world: World) -> None:
    world.moved_during_build = True
    out = _call(name="Foo")
    assert out.verdict == "complete"
    assert world.l2 == {} and len(handler_mod._PLAN_L1) == 0


def test_a_built_plan_is_stored_in_both_levels(world: World) -> None:
    async def call_and_store() -> None:
        body = CodeRenamePlanInput(org="o", namespace="n", name="Foo", new_name="Account")
        await handler_mod.handle_code_rename_plan(body)
        await asyncio.gather(*commit_cache._TASKS)  # the table write runs in the background

    asyncio.run(call_and_store())
    assert len(handler_mod._PLAN_L1) == 1 and len(world.l2) == 1


def test_a_member_rename_edits_self_calls(world: World) -> None:
    out = _call(name="pkg/models.py:5", new_name="length")
    assert out.target is not None and out.target.scope == "member"
    assert out.verdict == "complete", (out.causes, out.unresolved)
    assert "+    def length(self):" in out.diff and "+        return self.length()" in out.diff
    _apply(world, out.diff)


SUB = b"from .models import Foo\n\n\nclass Sub(Foo):\n    pass\n\n\nclass Leaf(Sub):\n    pass\n"


def _with_subclasses(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    source: bytes = SUB,
    classes: tuple[tuple[str, int], ...] = (("Sub", 4), ("Leaf", 8)),
) -> None:
    """pkg/sub.py, `source`, which holds no `size`, defines Foo's subclasses `classes`,
    each a (name, line) of a two-line class."""
    _add(world, {"pkg/sub.py": source})
    world.includes["pkg/sub.py"] = frozenset({"pkg/models.py"})
    owner = index_reads.def_of(ROWS["Foo"][0])
    subclasses = tuple(
        index_reads.def_of(_row(f"pkg.sub::{name}", "class", "pkg/sub.py", line, line + 1))
        for name, line in classes
    )

    async def family(*args: Any, **kwargs: Any) -> Family:
        return Family(
            owner=owner,
            subclasses=subclasses,
            bases=(),
            external_bases=(),
            overriders=(),
            overridden=(),
            complete=True,
        )

    monkeypatch.setattr(index_reads, "family", family)


def test_a_member_rename_reads_the_bases_of_subclasses_that_do_not_name_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_subclasses(world, monkeypatch)
    out = _call(name="pkg/models.py:5", new_name="length")
    # pkg/sub.py holds no `size`; read for the family's classes, its bases are Foo and Sub,
    # so `self.size()` reaches no base outside the family
    assert out.verdict == "complete", (out.causes, out.unresolved)
    assert [f.path for f in out.files] == ["pkg/models.py"]
    _apply(world, out.diff)


STUB = b"class Foo:\n    def save(self) -> None: ...\n    def size(self) -> int: ...\n"
OVERRIDE = b"from .models import Foo\n\n\nclass Sub(Foo):\n    def size(self):\n        return 2\n"


def _stub_twin(world: World, monkeypatch: pytest.MonkeyPatch, *, in_module: bool = True) -> None:
    """pkg/models.pyi declares Foo.size on line 3, pkg/models.py defines it on line 5 when
    `in_module`, and pkg/sub.py overrides it in Sub, which an inherits edge joins to the
    module's Foo alone: nothing imports a stub. The family is the real read."""
    if not in_module:
        _add(world, {"pkg/models.py": b"class Foo:\n    def save(self):\n        return 1\n"})
    _add(world, {"pkg/models.pyi": STUB, "pkg/sub.py": OVERRIDE})
    world.includes["pkg/sub.py"] = frozenset({"pkg/models.py"})
    stub_class = _row("pkg.models.__stub__::Foo", "class", "pkg/models.pyi", 1, 3)
    world.rows["Foo"] = [*ROWS["Foo"], stub_class]
    stub = _row("pkg.models.__stub__::Foo::size", "method", "pkg/models.pyi", 3, 3)
    world.rows["Foo.size"] = [*ROWS["size"], stub] if in_module else [stub]
    override = _row("pkg.sub::Sub::size", "method", "pkg/sub.py", 5, 6)
    world.rows["size"] = [*world.rows["Foo.size"], override]
    world.rows["Sub"] = [_row("pkg.sub::Sub", "class", "pkg/sub.py", 4, 6)]

    async def edges_for_symbols(
        repo: Any,
        org: str,
        ns: str,
        ids: list[str],
        *,
        direction: str,
        edge_kinds: list[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        parent = "id:pkg.models::Foo"
        if (direction, edge_kinds) != ("callers", ["inherits"]) or parent not in ids:
            return []
        return [{"from_symbol_id": "id:pkg.sub::Sub", "to_symbol_id": parent}]

    async def symbols_by_ids(repo: Any, org: str, ns: str, ids: list[str]) -> list[dict[str, Any]]:
        return [r for r in world.rows["Sub"] if r["symbol_id"] in ids]

    monkeypatch.setattr(FakeRepo, "edges_for_symbols", edges_for_symbols, raising=False)
    monkeypatch.setattr(FakeRepo, "symbols_by_ids", symbols_by_ids, raising=False)
    monkeypatch.setattr(index_reads, "family", _FAMILY)


@pytest.mark.parametrize(
    "named",
    [
        {"name": "pkg/models.pyi:3"},
        {"symbol_id": "id:pkg.models.__stub__::Foo::size"},
        {"name": "Foo.size"},
    ],
)
def test_a_member_named_through_its_stub_gets_the_plan_its_name_gets(
    world: World, monkeypatch: pytest.MonkeyPatch, named: dict[str, str]
) -> None:
    _stub_twin(world, monkeypatch)
    out = _call(**named, new_name="length")
    # the module's own definition heads the target, so its family holds Sub's override
    assert out.target is not None and out.target.site == "pkg/models.py:5"
    assert out.verdict == "review_unresolved", (out.causes, out.unresolved)
    sites = [(u.site, u.cause) for u in out.unresolved]
    assert ("pkg/sub.py:5:def size(self):", "override_family") in sites
    by_name = _call(name="Foo.size", new_name="length")  # the plan the first call kept
    assert by_name == out.model_copy(update={"trace_run_id": by_name.trace_run_id})


def test_a_member_only_a_stub_declares_takes_the_family_of_the_modules_class(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_twin(world, monkeypatch, in_module=False)
    out = _call(name="pkg/models.pyi:3", new_name="length")
    assert out.target is not None and out.target.site == "pkg/models.pyi:3"
    sites = [(u.site, u.cause) for u in out.unresolved]
    assert ("pkg/sub.py:5:def size(self):", "override_family") in sites


def test_a_site_in_a_subclass_file_read_for_its_bases_carries_its_line_text(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    mixed = SUB.replace(b"class Sub(Foo):", b"class Mixin:\n    pass\n\n\nclass Sub(Foo, Mixin):")
    _with_subclasses(world, monkeypatch, mixed, (("Sub", 8), ("Leaf", 12)))
    out = _call(name="pkg/models.py:5", new_name="length")
    # pkg/sub.py holds no `size` and is read for its bases: a base outside the family
    # makes Sub a site, listed with its line as every site is
    sites = [(u.site, u.cause) for u in out.unresolved]
    assert ("pkg/sub.py:8:class Sub(Foo, Mixin):", "override_family") in sites


def test_a_module_receiver_parses_its_package_again_for_the_attribute(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    use = b"from pkg import models\n\n\ndef run():\n    return models.Foo()\n"
    world.commit({"app/use.py": use})
    world.indexed["app/use.py"] = blob_sha(use)
    world.includes["app/use.py"] = frozenset({"pkg/__init__.py", "pkg/models.py"})
    world.state_value = world.head
    asked: list[tuple[str, tuple[str, ...]]] = []
    real = parse_pool.facts_for

    async def spy(items: Any, *, deadline: float) -> Any:
        asked.extend((item.path, item.names) for item in items)
        return await real(items, deadline=deadline)

    monkeypatch.setattr(parse_pool, "facts_for", spy)
    out = _call(name="Foo")
    # `models` is what pkg/__init__.py binds under that name, or its `__getattr__`, before
    # the submodule: the candidate is parsed again for both before the receiver is an edit
    assert out.verdict == "complete", (out.causes, out.unresolved)
    assert ("pkg/__init__.py", ("Foo", "Account", "__getattr__", "models")) in asked
    assert "+    return models.Account()" in out.diff
    _apply(world, out.diff)


class _Hierarchy:
    """Inherits edges under the owner `m::C0`: each class has `width` subclasses, `depth`
    levels deep."""

    def __init__(self, depth: int, width: int = 1) -> None:
        self.children: dict[str, list[str]] = {}
        level = ["id:m::C0"]
        for n in range(depth):
            below = [f"id:m::C{n + 1}_{i}_{j}" for i in range(len(level)) for j in range(width)]
            for i, parent in enumerate(level):
                self.children[parent] = below[i * width : (i + 1) * width]
            level = below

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
        if edge_kinds != ["inherits"] or direction != "callers":
            return []
        rows = [
            {"from_symbol_id": child, "to_symbol_id": parent}
            for parent in ids
            for child in self.children.get(parent, [])
        ]
        return rows[:limit]

    async def symbols_by_ids(self, org: str, ns: str, ids: list[str]) -> list[dict[str, Any]]:
        return [_row(i.removeprefix("id:"), "class", "m.py", 1, 2) for i in ids]


def _family(h: _Hierarchy) -> Family:
    owner = index_reads.def_of(_row("m::C0", "class", "m.py", 1, 2))
    return asyncio.run(index_reads.family(h, "o", "n", owner, (), ()))  # type: ignore[arg-type]


def test_a_family_is_complete_when_no_class_lies_past_its_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    whole = _family(_Hierarchy(depth=limits.FAMILY_DEPTH))
    assert whole.complete and len(whole.subclasses) == limits.FAMILY_DEPTH
    deeper = _family(_Hierarchy(depth=limits.FAMILY_DEPTH + 1))
    assert not deeper.complete and len(deeper.subclasses) == limits.FAMILY_DEPTH
    monkeypatch.setattr(index_reads, "MAX_FAMILY", 2)
    assert not _family(_Hierarchy(depth=1, width=2)).complete  # the read stopped at the cap
    assert _family(_Hierarchy(depth=1, width=1)).complete


class _Includes:
    """A file's include edges as the index holds them: its own import at 1.0, and the
    forward through the barrel it imports at BARREL_CONFIDENCE."""

    rows = (
        {"path": "src/a.ts", "to_qualified_name": "src/lib/index.ts", "confidence": 1.0},
        {
            "path": "src/a.ts",
            "to_qualified_name": "src/lib/redis.ts",
            "confidence": BARREL_CONFIDENCE,
        },
    )

    async def edges_for_symbols(
        self, org: str, ns: str, ids: list[str], *, min_confidence: float = 0.0, **_: Any
    ) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["confidence"] >= min_confidence]


def test_the_include_read_holds_a_files_own_imports_and_no_barrels_forwards() -> None:
    # a forward names no specifier the file writes: `redis` must not resolve to it
    got = asyncio.run(index_reads.includes(_Includes(), "o", "n", ["src/a.ts"]))  # type: ignore[arg-type]
    assert got == {"src/a.ts": frozenset({"src/lib/index.ts"})}


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"name": " ", "symbol_id": ""}, "name or symbol_id is required"),
        ({"name": "Foo", "changed_paths": ["/etc/passwd"]}, "changed_paths[0]"),
        ({"name": "Foo", "changed_paths": ["a.py", "../x.py"]}, "changed_paths[1]"),
        ({"name": "Foo", "changed_paths": ["C:/x.py"]}, "changed_paths[0]"),
        ({"name": "Foo", "changed_paths": ["a\0b"]}, "changed_paths[0]"),
        ({"name": "Foo", "changed_paths": ["  ./ "]}, "changed_paths[0]"),
    ],
)
def test_bad_inputs_answer_422(world: World, kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message.replace("[", r"\[")):
        _call(**kwargs)


def test_changed_paths_are_normalised() -> None:
    got = handler_mod.changed_paths([" ./app/use.py", ".\\pkg\\models.py", "app/use.py"])
    assert got == frozenset({"app/use.py", "pkg/models.py"})


def test_format_patch_over_mcp_is_a_422(world: World) -> None:
    with invocation.bind({"transport": "mcp"}), pytest.raises(ValidationError, match="over MCP"):
        _call(name="Foo", format="patch")


def test_a_line_that_starts_no_definition_is_404(world: World) -> None:
    with pytest.raises(NotFoundError):
        _call(name="pkg/models.py:4")


def test_several_qualified_names_answer_ambiguous(world: World) -> None:
    world.rows["save"] = [
        *ROWS["save"],
        _row("pkg.other::Bar::save", "method", "pkg/other.py", 3, 4),
    ]
    out = _call(name="save", new_name="store")
    assert out.verdict == "ambiguous" and out.target is None and out.files == []
    assert [c.symbol_id for c in out.candidates] == [
        "id:pkg.models::Foo::save",
        "id:pkg.other::Bar::save",
    ]
    assert world.traces[0]["route"] == "rename_plan_refused" and world.traces[0]["abstain"]


def test_an_unsupported_language_is_unavailable(world: World) -> None:
    world.rows["Foo"] = [_row("src.models::Foo", "class", "src/models.go", 1, 3)]
    out = _call(name="Foo")
    assert out.verdict == "unavailable" and out.causes == ["language_unsupported"]
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ("src/models.go:1:", "language_unsupported")
    ]
    assert set(out.next_steps) == {"language_unsupported"}
    assert world.traces[0]["route"] == "rename_plan_refused"


def test_a_grammar_whose_parser_does_not_load_is_unavailable(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(grammar: str) -> Any:
        raise ImportError("tree_sitter_python")

    monkeypatch.setattr(build_mod.declaration, "parser_for", missing)
    out = _call(name="Foo")
    assert out.verdict == "unavailable" and out.causes == ["parser_unavailable"]
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ("pkg/models.py:1:", "parser_unavailable")
    ]
    assert world.greps == 0 and world.traces[0]["route"] == "rename_plan_refused"


def test_a_kind_the_plan_does_not_rename_is_unavailable(world: World) -> None:
    world.rows["models"] = [_row("pkg::models", "module", "pkg/models.py", 1, 10)]
    out = _call(name="models")
    assert out.verdict == "unavailable" and out.causes == ["kind_unsupported"]
    assert [(u.site, u.cause) for u in out.unresolved] == [("pkg/models.py:1:", "kind_unsupported")]
    assert world.greps == 0 and world.traces[0]["route"] == "rename_plan_refused"


def test_an_invalid_new_name_is_refused(world: World) -> None:
    out = _call(name="Foo", new_name="class")
    assert out.verdict == "invalid_identifier" and out.diff == "" and out.patch_command == ""


def test_an_empty_index_head_is_unavailable(world: World) -> None:
    world.state_value = ""
    out = _call(name="Foo")
    assert out.verdict == "unavailable" and out.causes == ["no_index_head"]
    assert out.local_check == "" and out.target is None


def test_no_mirror_is_unavailable_and_not_cached(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none(cfg: Any, **_: Any) -> tuple[str, str]:
        return "", "no_mirror"

    monkeypatch.setattr(build_mod, "history_dir", none)
    out = _call(name="Foo")
    assert out.verdict == "unavailable" and out.causes == ["no_mirror"]
    assert len(handler_mod._PLAN_L1) == 0


def test_a_mirror_behind_is_unavailable(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def behind(cfg: Any, want: str, **_: Any) -> bool:
        return False

    monkeypatch.setattr(build_mod, "holds", behind)
    out = _call(name="Foo")
    assert out.verdict == "unavailable" and out.causes == ["mirror_behind"]
    assert out.next_steps["mirror_behind"].startswith("Call again shortly")


# `lib/` is an import root only through its own manifest (`py_layouts`)
ROOTED = {
    "lib/pyproject.toml": b'[project]\nname = "libpkg"\n',
    "lib/libpkg/__init__.py": b"",
    "lib/libpkg/models.py": b"class Bar:\n    pass\n",
    "app/run.py": b"from libpkg.models import Bar\n\n\ndef run():\n    return Bar()\n",
}


def _rooted(w: World) -> None:
    w.state_value = w.commit(ROOTED)
    w.indexed.update({p: blob_sha(d) for p, d in ROOTED.items()})
    w.rows["Bar"] = [_row("libpkg.models::Bar", "class", "lib/libpkg/models.py", 1, 2)]
    w.includes["app/run.py"] = frozenset({"lib/libpkg/models.py"})


def test_an_import_through_a_manifest_root_is_edited(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rooted(world)
    indexed: list[Any] = []
    real = build_mod.resolver

    def spy(*args: Any, **kwargs: Any) -> Any:
        indexed.append(args[2])
        return real(*args, **kwargs)

    monkeypatch.setattr(build_mod, "resolver", spy)
    out = _call(name="Bar", new_name="Baz")
    # imports resolve against every live path, package markers no candidate holds included
    assert "lib/libpkg/__init__.py" in indexed[0]
    assert out.verdict == "complete", (out.causes, out.unresolved)
    assert "+from libpkg.models import Baz" in out.diff and "+    return Baz()" in out.diff


def test_an_unread_manifest_leaves_rooted_imports_unresolved_and_unkept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rooted(world)
    meta = build_mod.gitrepo.blob_meta_at

    async def no_manifests(git_dir: str, rev: str, paths: Any) -> Any:
        if "lib/pyproject.toml" in paths:
            raise build_mod.gitrepo.GitError("git cat-file timed out")
        return await meta(git_dir, rev, paths)

    monkeypatch.setattr(build_mod.gitrepo, "blob_meta_at", no_manifests)
    out = _call(name="Bar", new_name="Baz")
    assert out.verdict == "review_unresolved"
    assert [u.site.split(":")[:2] for u in out.unresolved] == [
        ["app/run.py", "1"],
        ["app/run.py", "5"],
    ]
    assert "app/run.py" not in out.diff
    assert len(handler_mod._PLAN_L1) == 0 and world.l2 == {}


def test_changed_paths_are_never_edited(world: World) -> None:
    out = _call(name="Foo", changed_paths=["app/use.py"])
    assert out.verdict == "review_unresolved"
    assert "app/use.py" not in [f.path for f in out.files] and "app/use.py" not in out.diff
    assert {u.cause for u in out.unresolved} == {"changed_since_index"}
    assert all(u.site.startswith("app/use.py:") for u in out.unresolved)
    assert world.traces[0]["args"]["changed_paths"] == 1


def test_a_path_holding_a_newline_keys_another_plan_than_two_paths(world: World) -> None:
    joined = _call(name="Foo", changed_paths=["app/use.py\npkg/models.py"])
    both = _call(name="Foo", changed_paths=["app/use.py", "pkg/models.py"])
    assert [t["route"] for t in world.traces] == ["rename_plan", "rename_plan"]
    assert {"app/use.py", "pkg/models.py"} <= {f.path for f in joined.files}
    assert not {"app/use.py", "pkg/models.py"} & {f.path for f in both.files}


def test_an_index_stale_file_lists_its_sites(world: World) -> None:
    world.commit({"app/use.py": FILES["app/use.py"] + b"\n\ndef again():\n    return Foo()\n"})
    world.state_value = world.head
    out = _call(name="Foo")
    assert out.verdict == "review_unresolved"
    assert {u.cause for u in out.unresolved} == {"index_stale_file"}
    assert "app/use.py" not in [f.path for f in out.files]


def test_a_failed_search_lets_the_index_choose_the_files_and_keeps_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def timed_out(*args: Any, **kwargs: Any) -> list[str]:
        raise build_mod.gitrepo.GrepTimedOut("git grep timed out")

    async def chunks(self: FakeRepo, *args: Any, **kwargs: Any) -> tuple[list[Any], int]:
        return [{"path": "app/use.py"}, {"path": "pkg/__init__.py"}], 2

    monkeypatch.setattr(build_mod.gitrepo, "grep_paths", timed_out)
    monkeypatch.setattr(FakeRepo, "grep_files", chunks)
    out = _call(name="Foo")
    # the chunks' files and the definition's are planned, and the plan is never complete
    assert out.verdict == "review_unresolved" and out.epistemic == "lower_bound"
    assert out.causes[0] == "candidates_from_index" and "candidates_from_index" in out.next_steps
    assert out.unresolved == []
    assert [f.path for f in out.files] == ["app/use.py", "pkg/__init__.py", "pkg/models.py"]
    _apply(world, out.diff)
    assert len(handler_mod._PLAN_L1) == 0 and world.l2 == {}


@pytest.mark.parametrize(
    ("limit", "cause"),
    [("MAX_READ_BYTES", "bytes_capped"), ("MAX_CANDIDATE_FILES", "candidates_capped")],
)
def test_candidates_over_a_cap_answer_capped(
    world: World, monkeypatch: pytest.MonkeyPatch, limit: str, cause: str
) -> None:
    monkeypatch.setattr(build_mod, limit, 1)
    out = _call(name="Foo")
    assert out.verdict == "capped" and out.causes == [cause] and set(out.next_steps) == {cause}
    assert out.files == [] and out.diff == "" and out.patch_command == ""


BIG = b"from pkg.models import Foo\n\nx = Foo()\n" + b"#" * 200 + b"\n"
LATIN = b"from pkg.models import Foo\n\n# caf\xe9\nx = Foo()\n"


def test_a_file_over_the_size_limit_or_not_utf8_keeps_none_of_its_edits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build_mod.settings, "code_ingest_max_file_bytes", 200)
    _add(world, {"app/big.py": BIG, "app/latin.py": LATIN})
    for path in ("app/big.py", "app/latin.py"):
        world.includes[path] = frozenset({"pkg/models.py"})
    out = _call(name="Foo")
    assert out.verdict == "review_unresolved"
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ("app/big.py:0:", "file_too_large"),
        ("app/latin.py:0:", "not_utf8"),
    ]
    assert [f.path for f in out.files] == ["app/use.py", "pkg/__init__.py", "pkg/models.py"]
    _apply(world, out.diff)


def test_a_changed_file_over_the_size_limit_does_not_cap_the_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build_mod.settings, "code_ingest_max_file_bytes", 200)
    _add(world, {"app/big.py": BIG})
    world.includes["app/big.py"] = frozenset({"pkg/models.py"})
    code = ("app/use.py", "pkg/__init__.py", "pkg/models.py")
    # one byte past the other code files: counting the oversized file caps the plan
    monkeypatch.setattr(build_mod, "MAX_READ_BYTES", sum(len(FILES[p]) for p in code) + 1)
    out = _call(name="Foo", changed_paths=["app/big.py"])
    assert out.verdict == "review_unresolved" and "bytes_capped" not in out.causes
    assert ("app/big.py:0:", "file_too_large") in [(u.site, u.cause) for u in out.unresolved]
    assert [f.path for f in out.files] == ["app/use.py", "pkg/__init__.py", "pkg/models.py"]
    _apply(world, out.diff)


@pytest.mark.parametrize("cut", ["size_limit", "read_bytes"])
def test_text_and_notebooks_past_a_limit_are_left_unread_and_keep_the_diff(
    world: World, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    pad = b" " * 300 + b"\n"
    _add(
        world,
        {"data/big.json": b'{"model": "Foo"}\n' + pad, "notes/big.ipynb": b'["Foo()"]\n' + pad},
    )
    if cut == "size_limit":
        monkeypatch.setattr(build_mod.settings, "code_ingest_max_file_bytes", 200)
    else:  # the code candidates take every byte a build reads
        code = ("app/use.py", "pkg/__init__.py", "pkg/models.py")
        monkeypatch.setattr(build_mod, "MAX_READ_BYTES", sum(len(FILES[p]) for p in code))
    out = _call(name="Foo", include_mentions=True)
    # an unread notebook is still its site, at line 0; an unread text file caps the mentions
    assert out.verdict == "review_unresolved" and "mentions_capped" in out.causes
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ("notes/big.ipynb:0:", "unsupported_file")
    ]
    assert not any(m.startswith("data/") for m in out.mentions)
    assert [f.path for f in out.files] == ["app/use.py", "pkg/__init__.py", "pkg/models.py"]
    _apply(world, out.diff)


def test_text_read_last_leaves_the_follow_reads_the_bytes_the_code_does_not_take(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    star = b"from .models import *\n"
    use = b"from pkg import Foo\n\n\ndef run():\n    return Foo()\n"
    # README.md fills every byte the code candidates leave
    readme = b"Foo " + b"x" * (len(star) - 5) + b"\n"
    _add(world, {"pkg/__init__.py": star, "app/use.py": use, "README.md": readme})
    world.includes["app/use.py"] = frozenset({"pkg/__init__.py"})
    code = len(use) + len(FILES["pkg/models.py"])
    monkeypatch.setattr(build_mod, "MAX_READ_BYTES", code + len(star))
    out = _call(name="Foo")
    # pkg/__init__.py does not spell Foo: the module set follows it, read before the text
    assert out.verdict == "complete", (out.causes, out.unresolved)
    assert out.causes == ["mentions_capped"]
    assert "+from pkg import Account" in out.diff and "+    return Account()" in out.diff
    _apply(world, out.diff)


def test_a_file_the_index_does_not_hold_is_a_site_and_one_it_refuses_a_mention(
    world: World,
) -> None:
    use = b"from pkg.models import Foo\n\nx = Foo()\n"
    _add(world, {"app/extra.py": use, "vendor/lib.py": use}, indexed=False)
    out = _call(name="Foo", include_mentions=True)
    assert out.verdict == "review_unresolved"
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ("app/extra.py:1:from pkg.models import Foo", "outside_index")
    ]
    why = " (not indexed: excluded: pattern vendor/)"
    assert [m for m in out.mentions if m.startswith("vendor/")] == [
        "vendor/lib.py:1:from pkg.models import Foo" + why,
        "vendor/lib.py:3:x = Foo()" + why,
    ]
    assert {"app/extra.py", "vendor/lib.py"}.isdisjoint(f.path for f in out.files)


NEST = b"def outer():\n    def helper():\n        return 1\n\n    return helper()\n"


def test_a_nested_target_takes_no_site_from_a_file_that_cannot_name_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add(world, {"pkg/nest.py": NEST, "notes/demo.ipynb": b'{"cells": ["helper()"]}\n'})
    _add(world, {"app/loose.py": b"helper = 3\n"}, indexed=False)
    world.rows["helper"] = [_row("pkg.nest::outer::helper", "function", "pkg/nest.py", 2, 3)]
    looked_up: list[str] = []
    meta = build_mod.gitrepo.blob_meta_at

    async def spy(git_dir: str, rev: str, paths: Any) -> Any:
        looked_up.extend(paths)
        return await meta(git_dir, rev, paths)

    monkeypatch.setattr(build_mod.gitrepo, "blob_meta_at", spy)
    out = _call(name="helper", new_name="assist")
    # only pkg/nest.py can name it: the notebook and the file outside the index cannot
    assert out.target is not None and out.target.scope == "nested"
    assert out.verdict == "complete", (out.causes, out.unresolved)
    assert [f.path for f in out.files] == ["pkg/nest.py"]
    assert "+    def assist():" in out.diff and "+    return assist()" in out.diff
    _apply(world, out.diff)
    assert "notes/demo.ipynb" not in looked_up, "a file that gives no site is not read"


def _nested_with_others(w: World) -> None:
    """pkg/nest.py defines the nested `helper`; two other Python files name the word."""
    _add(
        w, {"pkg/nest.py": NEST, "app/a.py": b"# helper\nhelper = 1\n", "app/b.py": b"helper = 2\n"}
    )
    w.rows["helper"] = [_row("pkg.nest::outer::helper", "function", "pkg/nest.py", 2, 3)]


@pytest.mark.parametrize("limit", ["MAX_CANDIDATE_FILES", "MAX_READ_BYTES"])
def test_a_nested_target_meets_the_caps_with_its_definition_files_alone(
    world: World, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    _nested_with_others(world)
    monkeypatch.setattr(build_mod, limit, 1 if limit == "MAX_CANDIDATE_FILES" else len(NEST))
    out = _call(name="helper", new_name="assist")
    # the other files can only mention it: past a cap they are left unread
    assert out.verdict == "complete" and out.causes == ["mentions_capped"], out.unresolved
    assert [f.path for f in out.files] == ["pkg/nest.py"]
    _apply(world, out.diff)
    assert len(handler_mod._PLAN_L1) == 1


def test_a_nested_targets_other_file_parsed_late_caps_the_mentions_and_is_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _nested_with_others(world)
    release = threading.Event()
    real = parse_pool.file_facts

    def slow(path: str, *args: Any) -> Any:
        if path == "app/a.py":
            release.wait(10)
        return real(path, *args)

    # the window also holds the definition file's parse: start its child before timing
    parse_pool.bounded_parse.parse(parse_pool.declaration.parser_for("python"), b"x = 1\n")
    monkeypatch.setattr(parse_pool, "file_facts", slow)
    monkeypatch.setattr(build_mod, "PARSE_WINDOW_S", 0.5)
    out = _call(name="helper", new_name="assist", include_mentions=True)
    release.set()
    assert out.verdict == "complete" and "mentions_capped" in out.causes, out.unresolved
    assert not any(m.startswith("app/a.py") for m in out.mentions)
    assert [f.path for f in out.files] == ["pkg/nest.py"]
    assert len(handler_mod._PLAN_L1) == 1


@pytest.mark.parametrize("held", ["over_the_size_limit", "outside_the_index"])
def test_a_nested_targets_other_file_the_index_lacks_gives_mentions_or_caps_them(
    world: World, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    _nested_with_others(world)
    loose = b"# helper is named here\nhelper = 3\n"
    if held == "over_the_size_limit":
        monkeypatch.setattr(build_mod.settings, "code_ingest_max_file_bytes", len(NEST))
        _add(world, {"app/loose.py": loose + b"#" * len(NEST) + b"\n"})
    else:
        _add(world, {"app/loose.py": loose}, indexed=False)
    out = _call(name="helper", new_name="assist", include_mentions=True)
    assert out.verdict == "complete", (out.causes, out.unresolved)
    assert [f.path for f in out.files] == ["pkg/nest.py"]
    loose_mentions = [m for m in out.mentions if m.startswith("app/loose.py")]
    if held == "over_the_size_limit":  # left unread: the mentions are capped
        assert out.causes == ["mentions_capped"] and loose_mentions == []
    else:  # parsed for its mentions as an indexed file is: its code names another helper
        assert out.causes == [] and loose_mentions == ["app/loose.py:1:# helper is named here"]


def test_a_nested_target_the_parse_places_in_a_class_is_refused(world: World) -> None:
    _add(world, {"pkg/odd.py": b"class Outer:\n    def helper(self):\n        return 1\n"})
    # no row for Outer: the index reads the method as nested, and its other files as
    # mentions alone
    world.rows["helper"] = [_row("pkg.odd::Outer::helper", "method", "pkg/odd.py", 2, 3)]
    out = _call(name="helper", new_name="assist")
    assert out.verdict == "unavailable" and out.causes == ["definition_not_placed"]
    assert out.files == [] and out.diff == ""


@pytest.mark.parametrize("slow", ["pkg/models.py", "pkg/sub.py"])  # a candidate, a followed file
def test_a_batch_check_past_its_time_answers_503(
    world: World, monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    _with_subclasses(world, monkeypatch)
    meta = build_mod.gitrepo.blob_meta_at

    async def timed_out(git_dir: str, rev: str, paths: Any) -> Any:
        if slow in paths:
            raise build_mod.gitrepo.GitTimedOut("git cat-file timed out")
        return await meta(git_dir, rev, paths)

    monkeypatch.setattr(build_mod.gitrepo, "blob_meta_at", timed_out)
    with pytest.raises(OverloadedError, match="did not answer in time"):
        _call(name="pkg/models.py:5", new_name="length")
    assert len(handler_mod._PLAN_L1) == 0 and world.l2 == {}


BASE = b"class Base:\n    def length(self):\n        return 0\n"


@pytest.mark.parametrize(("others", "verdict"), [(499, "shadowing"), (500, "review_unresolved")])
def test_a_new_name_census_cut_short_keeps_a_member_rename_from_complete(
    world: World, monkeypatch: pytest.MonkeyPatch, others: int, verdict: str
) -> None:
    """Foo.size -> length, where Foo's base defines `length` in a file that does not
    spell `size`: the shadowing check finds Base.length in the new name's census alone."""
    _add(world, {"pkg/base.py": BASE})
    owner = index_reads.def_of(ROWS["Foo"][0])
    base = index_reads.def_of(_row("pkg.base::Base", "class", "pkg/base.py", 1, 3))

    async def family(*args: Any, **kwargs: Any) -> Family:
        return Family(
            owner=owner,
            subclasses=(),
            bases=(base,),
            external_bases=(),
            overriders=(),
            overridden=(),
            complete=True,
        )

    monkeypatch.setattr(index_reads, "family", family)
    monkeypatch.setattr(index_reads, "defs_named", _DEFS_NAMED)
    world.rows["length"] = [
        *(_row(f"m{i:03}::length", "function", f"m{i:03}.py", 1, 2) for i in range(others)),
        _row("pkg.base::Base::length", "method", "pkg/base.py", 2, 3),  # sorts last
    ]
    out = _call(name="pkg/models.py:5", new_name="length")
    assert out.verdict == verdict and out.epistemic != "exact", (out.causes, out.unresolved)
    if verdict == "shadowing":
        assert [(u.site, u.cause) for u in out.unresolved] == [("pkg/base.py:2:", "shadowing")]
    else:  # the census stopped before Base.length: the diff stands, and is not complete
        assert out.causes[0] == "new_name_too_common" and "new_name_too_common" in out.next_steps
        assert [f.path for f in out.files] == ["pkg/models.py"]


@pytest.mark.parametrize(
    ("name", "new_name", "scope"), [("Foo", "Account", "module"), ("helper", "assist", "nested")]
)
def test_a_new_name_census_cut_short_leaves_a_module_or_nested_rename_complete(
    world: World, monkeypatch: pytest.MonkeyPatch, name: str, new_name: str, scope: str
) -> None:
    """A Python module or nested target's shadowing check reads no new-name census."""
    _add(world, {"pkg/nest.py": NEST})
    world.rows["helper"] = [_row("pkg.nest::outer::helper", "function", "pkg/nest.py", 2, 3)]
    world.rows[new_name] = [
        _row(f"m{i:03}::{new_name}", "function", f"m{i:03}.py", 1, 2)
        for i in range(limits.MAX_SAME_NAME_DEFS + 1)
    ]
    monkeypatch.setattr(index_reads, "defs_named", _DEFS_NAMED)
    out = _call(name=name, new_name=new_name)
    assert out.target is not None and out.target.scope == scope
    assert out.verdict == "complete" and out.epistemic == "exact", (out.causes, out.unresolved)
    assert "new_name_too_common" not in out.causes
    _apply(world, out.diff)


@pytest.mark.parametrize(
    ("barrel", "census"),
    [
        ('export * from "./w";\nexport * from "./x";\n', True),
        ('export * from "./w";\nexport { Gizmo } from "./x";\n', False),
        ('export { Widget } from "./w";\n', False),
        # a file of the set with an `export *`: its explicit export of the new name wins
        ('export { Widget } from "./w";\nexport * from "./x";\n', True),
    ],
)
def test_a_new_name_census_cut_short_leaves_a_typescript_rename_through_a_barrel_unsure(
    world: World, monkeypatch: pytest.MonkeyPatch, barrel: str, census: bool
) -> None:
    """A barrel's other `export *`, or an `export *` beside a named re-export of the
    target, makes the shadowing check read the census, since it may reach a module
    defining the new name; one `export *`, or a named re-export alone, does not. Either
    way the TypeScript plan keeps its diff and is not complete (`scope_only`)."""
    _add(
        world,
        {
            "src/w.ts": b"export class Widget {}\n",
            "src/x.ts": b"export class Gizmo {}\n",
            "src/index.ts": barrel.encode(),
            "src/use.ts": b'import { Widget } from "./index";\nnew Widget();\n',
        },
    )
    world.rows["Widget"] = [_row("src.w::Widget", "class", "src/w.ts", 1, 1)]
    world.rows["Gadget"] = [
        _row(f"m{i:03}::Gadget", "class", f"m{i:03}.ts", 1, 1)
        for i in range(limits.MAX_SAME_NAME_DEFS + 1)
    ]
    monkeypatch.setattr(index_reads, "defs_named", _DEFS_NAMED)
    out = _call(name="Widget", new_name="Gadget")
    assert out.target is not None and out.target.scope == "module"
    assert ("new_name_too_common" in out.causes) == census, (out.causes, out.unresolved)
    assert out.verdict == "review_unresolved" and out.causes[0] == "scope_only"
    assert {f.path for f in out.files} == {"src/w.ts", "src/use.ts"} | (
        {"src/index.ts"} if "{ Widget }" in barrel else set()
    )
    _apply(world, out.diff)


@pytest.mark.parametrize(
    ("defines", "verdict"), [("Gadget", "shadowing"), ("Gizmo", "review_unresolved")]
)
def test_a_barrels_other_export_star_is_read_through_a_nested_barrel(
    world: World, monkeypatch: pytest.MonkeyPatch, defines: str, verdict: str
) -> None:
    """The plan reads the modules a barrel's other `export *` reaches, a nested barrel's
    included: one that defines the new name makes the barrel export it ambiguously."""
    _add(
        world,
        {
            "src/w.ts": b"export class Widget {}\n",
            "src/g.ts": b"export class Gadget {}\n",
            "src/index.ts": b'export * from "./w";\nexport * from "./services";\n',
            "src/services/index.ts": b'export * from "./account";\n',
            "src/services/account.ts": f"export class {defines} {{}}\n".encode(),
            "src/use.ts": b'import { Widget } from "./index";\nnew Widget();\n',
        },
    )
    world.rows["Widget"] = [_row("src.w::Widget", "class", "src/w.ts", 1, 1)]
    world.rows["Gadget"] = [
        _row("src.g::Gadget", "class", "src/g.ts", 1, 1),
        *(
            [_row("src.services.account::Gadget", "class", "src/services/account.ts", 1, 1)]
            * (defines == "Gadget")
        ),
    ]
    monkeypatch.setattr(index_reads, "defs_named", _DEFS_NAMED)
    out = _call(name="Widget", new_name="Gadget")
    assert out.verdict == verdict, (out.causes, out.unresolved)
    if verdict == "shadowing":
        assert [(u.site, u.cause) for u in out.unresolved] == [("src/index.ts:0:", "shadowing")]
    else:  # no site, but scope rules bind a TypeScript plan, not a type checker
        assert out.causes == ["scope_only"] and out.unresolved == []
        assert out.next_steps["scope_only"] == (
            "This plan is bound by scope, not by a type checker:"
            " run the project's type check and tests after applying."
        )
        _apply(world, out.diff)


def test_a_barrels_other_export_star_is_read_where_the_index_defines_no_new_name(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Widget -> Gadget: the index defines Gadget nowhere, yet the module the barrel's
    other `export *` reaches re-exports a package's binding under it, which the plan
    reads, so the barrel would export Gadget ambiguously."""
    _add(
        world,
        {
            "src/w.ts": b"export class Widget {}\n",
            "src/index.ts": b'export * from "./w";\nexport * from "./x";\n',
            "src/x.ts": b'export { Thing as Gadget } from "pkg";\n',
            "src/use.ts": b'import { Widget } from "./index";\nnew Widget();\n',
        },
    )
    world.rows["Widget"] = [_row("src.w::Widget", "class", "src/w.ts", 1, 1)]
    monkeypatch.setattr(index_reads, "defs_named", _DEFS_NAMED)
    out = _call(name="Widget", new_name="Gadget")
    assert out.verdict == "shadowing", (out.causes, out.unresolved)
    assert [(u.site, u.cause) for u in out.unresolved] == [("src/index.ts:0:", "shadowing")]


def test_a_barrel_no_candidate_imports_through_is_read_for_its_other_export_star(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Widget -> Gadget: src/index.ts never names Widget and no candidate imports through
    it, but its include edges reach the set and its text holds `export *`, so the plan
    reads it, and its other `export *` reaches the module that defines Gadget."""
    _add(
        world,
        {
            "src/w.ts": b"export class Widget {}\n",
            "src/x.ts": b"export class Gadget {}\n",
            "src/index.ts": b'export * from "./w";\nexport * from "./x";\n',
            "src/use.ts": b'import { Widget } from "./w";\nnew Widget();\n',
        },
    )
    world.includes["src/index.ts"] = frozenset({"src/w.ts", "src/x.ts"})
    world.includes["src/use.ts"] = frozenset({"src/w.ts"})
    world.rows["Widget"] = [_row("src.w::Widget", "class", "src/w.ts", 1, 1)]
    world.rows["Gadget"] = [_row("src.x::Gadget", "class", "src/x.ts", 1, 1)]
    monkeypatch.setattr(index_reads, "defs_named", _DEFS_NAMED)
    out = _call(name="Widget", new_name="Gadget")
    assert out.verdict == "shadowing", (out.causes, out.unresolved)
    assert [(u.site, u.cause) for u in out.unresolved] == [("src/index.ts:0:", "shadowing")]


@pytest.mark.parametrize("ext", ["jsx", "tsx"])
@pytest.mark.parametrize(
    ("new_name", "verdict"), [("card", "shadowing"), ("Tile", "review_unresolved")]
)
def test_a_component_renamed_to_a_lowercase_name_is_a_conflict_at_each_jsx_tag(
    world: World, ext: str, new_name: str, verdict: str
) -> None:
    """JSX reads a tag that starts with a lowercase letter as an element's name: `<card />`
    would render an unknown `card` element, not the component, so each tag of `Card` is a
    `shadowing` site. A name that starts with a capital edits the tags."""
    app = f"src/App.{ext}"
    _add(
        world,
        {
            f"src/Card.{ext}": b"export function Card() {}\n",
            app: (
                b'import { Card } from "./Card";\nexport const App = () => (\n'
                b"  <Card>\n    <Card />\n  </Card>\n);\n"
            ),
        },
    )
    world.rows["Card"] = [_row("src.Card::Card", "function", f"src/Card.{ext}", 1, 1)]
    out = _call(name="Card", new_name=new_name)
    assert out.verdict == verdict, (out.causes, out.unresolved)
    if verdict == "shadowing":
        tags = [f"{app}:3:<Card>", f"{app}:4:<Card />", f"{app}:5:</Card>"]
        assert [(u.site, u.cause) for u in out.unresolved] == [(t, "shadowing") for t in tags]
        assert out.files == [] and out.diff == ""
    else:
        assert out.causes[0] == "scope_only" and out.unresolved == []
        assert "+  <Tile>\n+    <Tile />\n+  </Tile>\n" in out.diff
        _apply(world, out.diff)


def test_a_component_file_that_names_a_typescript_definition_is_a_site_and_never_edited(
    world: World,
) -> None:
    """The plan parses no `.vue` file: one that names the target is an `unsupported_file`
    site at its first line that does, and the diff leaves it alone."""
    _add(
        world,
        {
            "src/models.ts": b"export class Widget {}\n",
            "src/use.ts": b'import { Widget } from "./models";\nnew Widget();\n',
            "src/App.vue": (
                b'<script setup lang="ts">\nimport { Widget } from "./models";\n'
                b"const w = new Widget();\n</script>\n"
            ),
        },
    )
    world.rows["Widget"] = [_row("src.models::Widget", "class", "src/models.ts", 1, 1)]
    out = _call(name="Widget", new_name="Gadget")
    assert out.verdict == "review_unresolved", (out.causes, out.unresolved)
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ('src/App.vue:2:import { Widget } from "./models";', "unsupported_file")
    ]
    assert [f.path for f in out.files] == ["src/models.ts", "src/use.ts"]
    _apply(world, out.diff)


def _parsed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The paths every Pass A of the test parses, in order."""
    parsed: list[str] = []
    real = parse_pool.facts_for

    async def spy(items: Any, *, deadline: float) -> Any:
        parsed.extend(item.path for item in items)
        return await real(items, deadline=deadline)

    monkeypatch.setattr(parse_pool, "facts_for", spy)
    return parsed


@pytest.mark.parametrize(("cap", "read"), [(2, True), (1, False)])
def test_every_followed_read_of_a_plan_counts_against_one_cap(
    world: World, monkeypatch: pytest.MonkeyPatch, cap: int, read: bool
) -> None:
    """The subclass file read for its bases takes one of the plan's MAX_FOLLOW reads, so
    the module round after it reads pkg/__init__.py only when one is left."""
    _with_subclasses(world, monkeypatch)
    _add(world, {"app/run.py": b"from pkg import Foo\n\n\ndef run():\n    return Foo().size()\n"})
    world.includes["app/run.py"] = frozenset({"pkg/__init__.py"})
    parsed = _parsed(monkeypatch)
    monkeypatch.setattr(build_mod, "MAX_FOLLOW", cap)
    _call(name="pkg/models.py:5", new_name="length")
    assert "pkg/sub.py" in parsed
    assert ("pkg/__init__.py" in parsed) is read


# the files that import pkg/models.py and never name Foo: one star-imports it, one imports a
# name of it, and one star-imports a barrel that star-imports it
IMPORTERS = {
    "app/plain.py": b"from pkg.models import make\n\nn = len(make())\n",
    "app/barrel.py": b"from pkg.models import *\n",
    "app/far.py": b"from app.barrel import *\n\nn = len([])\n",
}


def _with_importers(world: World, stars: bytes) -> None:
    """IMPORTERS and app/stars.py, `stars`, with their include edges."""
    _add(world, {**IMPORTERS, "app/stars.py": stars})
    world.includes.update(
        {p: frozenset({"pkg/models.py"}) for p in ("app/plain.py", "app/barrel.py", "app/stars.py")}
    )
    world.includes["app/far.py"] = frozenset({"app/barrel.py"})


@pytest.mark.parametrize(
    ("stars", "line"),
    [
        (b"from pkg.models import *\n\nn = len([])\n", 3),
        (b"from pkg.models import*\n\nn = len([])\n", 3),
        (b"from pkg.models import\t*\n\nn = len([])\n", 3),
        # a backslash continues the star import onto the star's line
        (b"from pkg.models import \\\n    *\n\nn = len([])\n", 4),
        (b"from pkg.models import \\\r\n    *\r\n\r\nn = len([])\r\n", 4),
    ],
)
def test_a_file_that_star_imports_the_set_and_never_names_the_target_is_read_for_shadowing(
    world: World, monkeypatch: pytest.MonkeyPatch, stars: bytes, line: int
) -> None:
    """Foo -> len: the star imports of pkg/models.py, and of a barrel of it, would hand
    the class to the `len` reads of files the old name's search does not find."""
    _with_importers(world, stars)
    parsed = _parsed(monkeypatch)
    out = _call(name="Foo", new_name="len")
    assert out.verdict == "shadowing", (out.causes, out.unresolved)
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ("app/far.py:3:n = len([])", "shadowing"),
        (f"app/stars.py:{line}:n = len([])", "shadowing"),
    ]
    assert {"app/barrel.py", "app/far.py", "app/stars.py"} <= set(parsed)
    assert "app/plain.py" not in parsed  # no star import: its `len` stays the builtin


@pytest.mark.parametrize(
    ("cap", "sites"), [(0, ["app/barrel.py", "app/stars.py"]), (1, ["app/far.py", "app/stars.py"])]
)
def test_a_star_importer_past_the_follow_cap_is_a_site(
    world: World, monkeypatch: pytest.MonkeyPatch, cap: int, sites: list[str]
) -> None:
    """With room for app/barrel.py alone, app/stars.py is not followed: its include edges
    are never read."""
    _with_importers(world, b"from pkg.models import *\n\nn = len([])\n")
    includes = index_reads.includes
    asked: list[str] = []

    async def spy(repo: Any, org: str, ns: str, paths: Any) -> dict[str, frozenset[str]]:
        asked.extend(paths)
        return await includes(repo, org, ns, paths)

    monkeypatch.setattr(index_reads, "includes", spy)
    monkeypatch.setattr(build_mod, "MAX_FOLLOW", cap)
    out = _call(name="Foo", new_name="len")
    assert out.verdict == "review_unresolved", (out.causes, out.unresolved)
    assert [(u.site, u.cause) for u in out.unresolved] == [
        (f"{p}:0:", "star_import") for p in sites
    ]
    assert "app/stars.py" not in asked
    assert [f.path for f in out.files] == ["app/use.py", "pkg/__init__.py", "pkg/models.py"]


def test_a_star_importer_of_a_file_the_last_round_adds_to_the_set_is_a_site(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Foo -> len in one round: app/barrel.py, followed in it, joins the set after it, and
    app/far.py, which star-imports it, is found then and never read."""
    monkeypatch.setattr(build_mod, "MODULE_ROUNDS", 1)
    _with_importers(world, b"from pkg.models import make\n\nn = len(make())\n")
    parsed = _parsed(monkeypatch)
    out = _call(name="Foo", new_name="len")
    assert out.verdict == "review_unresolved", (out.causes, out.unresolved)
    assert [(u.site, u.cause) for u in out.unresolved] == [("app/far.py:0:", "star_import")]
    assert "app/far.py" not in parsed


@pytest.mark.parametrize(("call", "site"), [("len(df)", 0), ("len(Foo())", 3)])
def test_a_notebook_that_star_imports_the_set_is_a_site_and_never_parsed(
    world: World, monkeypatch: pytest.MonkeyPatch, call: str, site: int
) -> None:
    """Foo -> len: the index reads the notebook's imports, the plan does not parse it. One
    that never names Foo is a star_import site at line 0; a candidate notebook keeps its
    own unsupported_file site, at the old name."""
    notebook = (
        b'{"cells": [{"cell_type": "code", "source": [\n'
        b'  "from pkg.models import *\\n",\n'
        b'  "n = %s\\n"\n'
        b"]}]}\n" % call.encode()
    )
    _add(world, {"nb/analysis.ipynb": notebook})
    world.includes["nb/analysis.ipynb"] = frozenset({"pkg/models.py"})
    parsed = _parsed(monkeypatch)
    out = _call(name="Foo", new_name="len")
    assert out.verdict == "review_unresolved", (out.causes, out.unresolved)
    cause = "unsupported_file" if site else "star_import"
    assert [(u.site.split(":", 2)[:2], u.cause) for u in out.unresolved] == [
        (["nb/analysis.ipynb", str(site)], cause)
    ]
    assert "nb/analysis.ipynb" not in parsed
    assert [f.path for f in out.files] == ["app/use.py", "pkg/__init__.py", "pkg/models.py"]


def _star_greps(monkeypatch: pytest.MonkeyPatch, error: str = "") -> list[dict[str, Any]]:
    """The keyword arguments of each star grep, with its pathspecs and when it ran; each
    raises `error`, a `gitrepo` exception, when one is named."""
    grep = build_mod.gitrepo.grep_paths
    greps: list[dict[str, Any]] = []

    async def spy(git_dir: str, rev: str, pattern: Any, paths: Any, **kwargs: Any) -> list[str]:
        if pattern in {g.pattern for g in build_mod._STAR_GREPS.values()}:
            greps.append({**kwargs, "paths": paths, "at": time.monotonic()})
            if error:
                raise getattr(build_mod.gitrepo, error)("git grep cut short")
        return await grep(git_dir, rev, pattern, paths, **kwargs)

    monkeypatch.setattr(build_mod.gitrepo, "grep_paths", spy)
    return greps


def test_one_star_grep_answers_every_plan_at_a_commit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two targets at one commit share the grep of its Python files, a JavaScript
    namespace import aside; a new commit greps again."""
    _with_importers(world, b"from pkg.models import *\n\nn = len([])\n")
    _add(world, {"web/app.js": b'import * as models from "./models";\n'})
    greps = _star_greps(monkeypatch)
    parsed = _parsed(monkeypatch)
    assert _call(name="Foo", new_name="len").verdict == "shadowing"
    parsed.clear()
    _call(name="make", new_name="build")
    assert "app/stars.py" in parsed and len(greps) == 1
    assert build_mod._STARS.get((world.git_dir, world.head, (), build_mod._PY_STARS.pattern)) == {
        "app/barrel.py",
        "app/far.py",
        "app/stars.py",
    }
    _add(world, {"app/more.py": b"from pkg.models import *\n"})
    _call(name="Foo", new_name="len")
    assert len(greps) == 2


@pytest.mark.parametrize("prefixes", [("app/", "pkg/", "lib[1]/"), ()])
def test_the_star_grep_reads_python_files_in_any_case_under_prefixes_as_written(
    world: World, monkeypatch: pytest.MonkeyPatch, prefixes: tuple[str, ...]
) -> None:
    """Foo -> len: a star importer whose suffix is upper case, under a prefix that holds a
    pathspec wildcard, is read for its `len`."""
    monkeypatch.setattr(build_mod.repo_for_namespace("o", "n"), "path_prefixes", prefixes)
    _add(world, {"lib[1]/sub/stars.PY": b"from pkg.models import *\n\nn = len([])\n"})
    world.includes["lib[1]/sub/stars.PY"] = frozenset({"pkg/models.py"})
    out = _call(name="Foo", new_name="len")
    assert out.verdict == "shadowing", (out.causes, out.unresolved)
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ("lib[1]/sub/stars.PY:3:n = len([])", "shadowing")
    ]


def test_the_star_grep_runs_in_what_the_build_deadline_leaves(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its timeout is what BUILD_DEADLINE_S leaves after the request's start."""
    _with_importers(world, b"from pkg.models import *\n\nn = len([])\n")
    monkeypatch.setattr(build_mod, "BUILD_DEADLINE_S", 100.0)
    greps = _star_greps(monkeypatch)
    started = time.monotonic()
    _call(name="Foo", new_name="len")
    (grep,) = greps
    assert started + 100.0 - grep["at"] <= grep["timeout_s"] <= 100.0


@pytest.mark.parametrize("error", ["GrepTimedOut", "GitError"])
def test_a_star_grep_cut_short_counts_every_importer_and_keeps_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    """Foo -> len: the plan cannot tell which importer star-imports the set, so each is
    followed as if it did. The build does not grep again, and the plan and the grep's
    answer are not kept: the next call greps."""
    _with_importers(world, b"from pkg.models import make\n\nn = len(make())\n")
    greps = _star_greps(monkeypatch, error)
    parsed = _parsed(monkeypatch)
    out = _call(name="Foo", new_name="len")
    assert out.verdict == "shadowing", (out.causes, out.unresolved)
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ("app/far.py:3:n = len([])", "shadowing")
    ]
    assert {"app/plain.py", "app/stars.py"} <= set(parsed)  # no star import, followed
    assert len(greps) == 1 and len(handler_mod._PLAN_L1) == 0 and world.l2 == {}
    _call(name="Foo", new_name="len")
    assert len(greps) == 2


def test_a_star_importer_that_is_not_utf8_is_a_site(world: World) -> None:
    """Foo -> len: the build reads app/stars.py and cannot parse it, so the shadowing check
    does not see its `len`."""
    _add(world, {"app/stars.py": b"from pkg.models import *\n\xff\nn = len([])\n"})
    world.includes["app/stars.py"] = frozenset({"pkg/models.py"})
    out = _call(name="Foo", new_name="len")
    assert out.verdict == "review_unresolved", (out.causes, out.unresolved)
    assert [(u.site, u.cause) for u in out.unresolved] == [("app/stars.py:0:", "star_import")]


def test_an_importer_read_cut_at_its_bound_is_edges_capped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Foo -> len: an importer past the include-edge read's bound may star-import the set,
    so the plan keeps its diff and is not complete."""
    importers = index_reads.importers

    async def cut(*args: Any) -> tuple[frozenset[str], bool]:
        found, _cut = await importers(*args)
        return found, True

    monkeypatch.setattr(index_reads, "importers", cut)
    out = _call(name="Foo", new_name="len")
    assert out.verdict == "review_unresolved" and out.unresolved == []
    assert out.causes == ["edges_capped", "mentions_unlisted"]
    assert [f.path for f in out.files] == ["app/use.py", "pkg/__init__.py", "pkg/models.py"]


def test_a_member_rename_reads_no_importers(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _with_importers(world, b"from pkg.models import *\n\nn = len([])\n")

    async def importers(*args: Any) -> tuple[frozenset[str], bool]:
        raise AssertionError("only a module target's shadowing reads star importers")

    monkeypatch.setattr(index_reads, "importers", importers)
    out = _call(name="pkg/models.py:5", new_name="length")
    assert out.verdict == "complete", (out.causes, out.unresolved)


@pytest.mark.parametrize(("bound", "cut"), [(50_000, False), (3, True)])
def test_the_importers_of_files_are_the_files_of_the_include_edges_into_them(
    monkeypatch: pytest.MonkeyPatch, bound: int, cut: bool
) -> None:
    """A read that returns its bound of rows may have left importers out."""
    monkeypatch.setattr(index_reads, "_INCLUDES_PER_READ", bound)

    class Repo:
        def __init__(self) -> None:
            self.asked: list[tuple[list[str], dict[str, Any]]] = []

        async def edges_for_symbols(
            self, org: str, ns: str, ids: list[str], **kwargs: Any
        ) -> list[dict[str, Any]]:
            self.asked.append((list(ids), kwargs))
            return [{"path": "app/a.py"}, {"path": "app/b.py"}, {"path": "app/a.py"}]

    repo = Repo()
    got = asyncio.run(index_reads.importers(repo, "o", "n", ["pkg/m.py", "pkg/m.py"]))  # type: ignore[arg-type]
    assert got == ({"app/a.py", "app/b.py"}, cut)
    assert repo.asked == [
        (
            [file_symbol_id("pkg/m.py")],
            {
                "direction": "callers",
                "edge_kinds": ["includes"],
                "limit": bound,
                "min_confidence": 0.0,
            },
        )
    ]


class _EdgeReads:
    """edges_for_symbols that records the ids of each read."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    async def edges_for_symbols(self, org: str, ns: str, ids: list[str], **_: Any) -> list[Any]:
        self.asked.append(list(ids))
        return []


@pytest.mark.parametrize(("defs", "too_common"), [(250, False), (251, True)])
def test_the_edge_read_takes_every_census_id_or_the_targets_alone(
    defs: int, too_common: bool
) -> None:
    # each definition has a parser and a compiler row: 251 definitions are 502 ids
    same = tuple(
        index_reads.def_of(
            {**_row(f"m{i}::run", "function", f"m{i}.py", 1, 2), "tier_ids": [f"scip:m{i}"]}
        )
        for i in range(defs)
    )
    repo = _EdgeReads()
    got = index_reads.use_edges(repo, "o", "n", same[:1], same, too_common=False)  # type: ignore[arg-type]
    _, causes = asyncio.run(got)
    assert repo.asked == [list(same[0].ids) if too_common else [i for d in same for i in d.ids]]
    assert causes == (("name_too_common",) if too_common else ())


def test_page_two_renders_from_the_mirror_only(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reply_mod.patch, "page_tokens", lambda start, lists: 1)
    whole = _call(name="Foo", format="patch")
    first = _call(name="Foo")
    assert first.next_offset == 1 and len(first.files) == 1
    reads: list[list[str]] = []
    real = reply_mod.gitrepo.read_blobs

    async def read_blobs(git_dir: str, oids: list[str], **kwargs: Any) -> dict[str, Any]:
        reads.append(list(oids))
        return await real(git_dir, oids, **kwargs)

    monkeypatch.setattr(reply_mod.gitrepo, "read_blobs", read_blobs)
    pages = [first]
    while pages[-1].next_offset is not None:
        pages.append(_call(name="Foo", offset=pages[-1].next_offset))
    assert len(pages) == 3 and all(p.plan_id == first.plan_id for p in pages)
    assert "".join(p.diff for p in pages) == whole.diff and whole.next_offset is None
    assert [f.path for p in pages for f in p.files] == [f.path for f in whole.files]
    assert reads == [[p.files[0].old_blob] for p in pages[1:]]
    assert pages[1].unresolved == [] and pages[1].mentions == []
    for p in pages:
        _apply(world, p.diff)
    assert {t["route"] for t in world.traces[2:]} == {"rename_plan_cached"}


def test_an_offset_past_the_files_is_a_422(world: World) -> None:
    with pytest.raises(ValidationError, match="beyond the plan's 3 files"):
        _call(name="Foo", offset=4)


def test_format_patch_with_an_offset_returns_every_file(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(limits, "PAGE_TOKENS", 1)
    monkeypatch.setattr(reply_mod.patch, "page_tokens", lambda start, lists: 1)
    whole = _call(name="Foo", format="patch", changed_paths=["app/use.py"])
    paged = _call(name="Foo", format="patch", changed_paths=["app/use.py"], offset=1)
    assert paged.next_offset is None and paged.diff == whole.diff
    assert [f.path for f in paged.files] == [f.path for f in whole.files]
    assert paged.unresolved == whole.unresolved and paged.unresolved
    # an offset past the files is still the whole plan: patch does not page
    past = _call(name="Foo", format="patch", changed_paths=["app/use.py"], offset=50)
    assert past.diff == whole.diff and past.next_offset is None


def test_a_page_blob_that_does_not_match_answers_503(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _call(name="Foo")

    async def wrong(git_dir: str, oids: list[str], **kwargs: Any) -> dict[str, Any]:
        return {oid: b"something else\n" for oid in oids}

    monkeypatch.setattr(reply_mod.gitrepo, "read_blobs", wrong)
    with pytest.raises(OverloadedError, match="retry shortly"):
        _call(name="Foo")


def test_only_an_edit_its_blob_does_not_hold_is_reported_as_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def disagree(*args: Any, **kwargs: Any) -> bytes:
        raise ValueError("app/use.py: the edit is not Foo")

    monkeypatch.setattr(assemble, "apply_edits", disagree)
    with pytest.raises(LoomServerError, match="edits do not match the files at as_of"):
        _call(name="Foo")

    async def unreadable(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("an edge row this build cannot read")

    monkeypatch.setattr(index_reads, "use_edges", unreadable)
    with pytest.raises(ValueError, match="an edge row this build cannot read"):
        _call(name="Foo")


def test_a_crlf_file_adds_its_cause(world: World) -> None:
    crlf = FILES["app/use.py"].replace(b"\n", b"\r\n")
    world.commit({"app/use.py": crlf})
    world.indexed["app/use.py"] = blob_sha(crlf)
    world.state_value = world.head
    out = _call(name="Foo")
    assert "crlf_file" in out.causes and "crlf_file" in out.next_steps
    _apply(world, out.diff)


def test_plan_and_rendering_run_on_the_pass_pool(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    real = parse_pool.run

    async def spy(fn: Any, *args: Any, **kwargs: Any) -> Any:
        ran.append(fn.__name__)
        return await real(fn, *args, **kwargs)

    monkeypatch.setattr(parse_pool, "run", spy)
    _call(name="Foo")
    _call(name="Foo")
    assert "plan_from_facts" in ran and ran.count("render_page") == 2
    assert "module_set" in ran


def test_a_parse_past_the_deadline_is_served_and_not_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    real = parse_pool.file_facts

    def slow(path: str, *args: Any) -> Any:
        if path == "app/use.py":
            release.wait(10)
        return real(path, *args)

    # the window also holds the definition file's parse: start its child before timing
    parse_pool.bounded_parse.parse(parse_pool.declaration.parser_for("python"), b"x = 1\n")
    monkeypatch.setattr(parse_pool, "file_facts", slow)
    monkeypatch.setattr(build_mod, "PARSE_WINDOW_S", 0.5)
    started = time.monotonic()
    out = _call(name="Foo")
    took = time.monotonic() - started
    release.set()
    assert took < 5
    assert out.verdict == "review_unresolved"
    assert ("app/use.py:0:", "parse_deadline") in [(u.site, u.cause) for u in out.unresolved]
    assert len(handler_mod._PLAN_L1) == 0 and world.l2 == {}


def test_a_job_queued_past_its_deadline_does_not_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    parsed: list[bytes] = []
    monkeypatch.setattr(parse_pool.bounded_parse, "parse", lambda p, s: parsed.append(s))
    item = parse_pool.ParseItem("a.py", "0" * 40, "python", b"x = 1\n", ("x",))
    assert parse_pool._job(item, time.monotonic() - 1) is parse_pool._LATE
    assert parsed == []


def test_a_late_parse_lands_in_the_facts_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    real = parse_pool.file_facts

    def slow(*args: Any) -> Any:
        release.wait(10)
        return real(*args)

    monkeypatch.setattr(parse_pool, "file_facts", slow)
    item = parse_pool.ParseItem("a.py", blob_sha(b"Foo = 1\n"), "python", b"Foo = 1\n", ("Foo",))

    async def go() -> parse_pool.Parsed:
        got = await parse_pool.facts_for([item], deadline=time.monotonic() + 0.2)
        release.set()
        for _ in range(100):
            if parse_pool._cached(item) is not None:
                break
            await asyncio.sleep(0.05)
        return got

    got = asyncio.run(go())
    assert got.late == ["a.py"] and got.facts == {}
    assert parse_pool._FACTS.get(parse_pool._key(item)) is not None


def test_a_subclass_in_a_late_definition_file_keeps_the_plan(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Foo.size lives in pkg/models.py, which also defines Sub. The definition file's
    first parse misses the window and is cached when it finishes; the family follow
    reads those facts. The plan keeps the rename."""
    source = FILES["pkg/models.py"] + b"\nclass Sub(Foo):\n    pass\n"
    _add(world, {"pkg/models.py": source})
    owner = index_reads.def_of(ROWS["Foo"][0])
    sub = index_reads.def_of(_row("pkg.models::Sub", "class", "pkg/models.py", 12, 13))

    async def family(*args: Any, **kwargs: Any) -> Family:
        return Family(
            owner=owner,
            subclasses=(sub,),
            bases=(),
            external_bases=(),
            overriders=(),
            overridden=(),
            complete=True,
        )

    monkeypatch.setattr(index_reads, "family", family)
    parse_pool._FACTS.clear()
    release = threading.Event()
    real = parse_pool.file_facts

    def slow(path: str, *args: Any) -> Any:
        if path == "pkg/models.py" and not release.is_set():
            release.wait(10)
        return real(path, *args)

    real_for = parse_pool.facts_for

    async def spy(items: Any, *, deadline: float) -> Any:
        got = await real_for(items, deadline=deadline)
        if any(item.path == "pkg/models.py" for item in items) and "pkg/models.py" in got.late:
            release.set()
            item = next(item for item in items if item.path == "pkg/models.py")
            for _ in range(100):
                if parse_pool._cached(item) is not None:
                    break
                await asyncio.sleep(0.02)
        return got

    monkeypatch.setattr(parse_pool, "file_facts", slow)
    monkeypatch.setattr(parse_pool, "facts_for", spy)
    monkeypatch.setattr(build_mod, "PARSE_WINDOW_S", 0.5)
    parse_pool.bounded_parse.parse(parse_pool.declaration.parser_for("python"), b"x = 1\n")
    try:
        out = _call(name="pkg/models.py:5", new_name="length")
    finally:
        release.set()
    assert out.files and "parse_deadline" not in out.causes, (out.causes, out.unresolved)
    assert "+    def length(self):" in out.diff
    _apply(world, out.diff)


def test_a_retry_keeps_the_request_start_deadline(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    deadlines: list[float] = []
    real = parse_pool.facts_for

    async def spy(items: Any, *, deadline: float) -> Any:
        deadlines.append(deadline)
        return await real(items, deadline=deadline)

    monkeypatch.setattr(parse_pool, "facts_for", spy)
    # both far off, so a loaded host parses in time; the retry's own start would be later
    monkeypatch.setattr(build_mod, "PARSE_WINDOW_S", 100.0)
    monkeypatch.setattr(build_mod, "BUILD_DEADLINE_S", 100.0)
    grep = build_mod.gitrepo.grep_paths

    async def unhurried(*args: Any, **kwargs: Any) -> list[str]:
        # the windows above leave the search its 0.1 s floor, which a loaded host misses
        return await grep(*args, **{**kwargs, "timeout_s": 30.0})

    monkeypatch.setattr(build_mod.gitrepo, "grep_paths", unhurried)
    world.moved_during_build = True  # the first build is not kept, so the retry builds
    world.next_states = [world.head, "f" * 40]  # the head moves once, under the first build
    started = time.monotonic()
    out = _call(name="Foo")
    assert out.verdict == "complete" and out.as_of == world.head
    assert len(deadlines) == 2 and deadlines[0] == deadlines[1]
    assert started <= deadlines[0] - 100.0 <= time.monotonic()


def _target() -> TargetInfo:
    return TargetInfo(
        symbol_id="id:x",
        qualified_name="pkg.models::Foo",
        kind="class",
        site="pkg/models.py:1",
        tier="treesitter",
        scope="module",
        old_name="Foo",
        new_name="Account",
    )


def _ask(offset: int = 0, mentions: bool = True) -> reply_mod.Ask:
    return reply_mod.Ask("o", "n", mentions, offset, False, "t" * 32)


def _page(plan: Plan, blobs: dict[str, bytes], offset: int = 0) -> CodeRenamePlanOutput:
    return asyncio.run(reply_mod.reply(plan, _ask(offset), blobs)).out


def _file(path: str, n_edits: int) -> tuple[FilePlan, dict[str, bytes]]:
    data = b"".join(b"Foo = %d\n" % i for i in range(n_edits))
    edits: list[Edit] = [(i + 1, 0, 3, "Account") for i in range(n_edits)]
    plan = assemble._file_plan(path, (blob_sha(data), data), edits, "Foo")
    return plan, {blob_sha(data): data}


def test_page_one_with_full_lists_stays_under_the_reply_size() -> None:
    long = "d" * 180
    sites = [(f"{long}/{i:03}.py:{i}:{'x' * 100}", "dynamic_dispatch") for i in range(400)]
    kept, over = assemble._kept_unresolved(sites)
    assert over and len(kept) < 200
    mentions = [f"{long}/{i:03}.md:{i}:{'y' * 100}" for i in range(200)]
    listed = assemble._prefix(mentions, limits.MENTIONS_MAX_CHARS, assemble._string_chars)
    assert len(listed) < 200
    plan = Plan(
        verdict="capped",
        causes=("unresolved_capped", "mentions_capped", "dynamic_dispatch"),
        as_of="a" * 40,
        target=_target(),
        unresolved=tuple(kept),
        unresolved_count=400,
        mentions=tuple(listed),
        mentions_count=200,
    )
    out = _page(plan, {})
    assert reply_chars(out.model_dump(mode="json")) <= MCP_REPLY_MAX_CHARS


def test_page_one_with_sites_and_a_diff_stays_under_the_reply_size() -> None:
    files, blobs = zip(*(_file(f"{'p' * 50}/m{i:03}.py", 40) for i in range(30)), strict=True)
    sites = tuple((f"{'s' * 50}/{i:03}.py:{i}:{'x' * 100}", "dynamic_dispatch") for i in range(150))
    plan = Plan(
        verdict="review_unresolved",
        causes=("dynamic_dispatch",),
        as_of="a" * 40,
        target=_target(),
        files=files,
        unresolved=sites,
        unresolved_count=150,
        edits_count=1200,
    )
    out = _page(plan, {k: v for b in blobs for k, v in b.items()})
    assert out.files and out.diff and out.next_offset is not None
    assert reply_chars(out.model_dump(mode="json")) <= MCP_REPLY_MAX_CHARS


def test_one_file_over_the_reply_size_is_listed_without_its_diff() -> None:
    big, blobs = _file("pkg/big.py", 2_000)
    plan = Plan(
        verdict="complete",
        causes=(),
        as_of="a" * 40,
        target=_target(),
        files=(big,),
        edits_count=2_000,
    )
    out = _page(plan, blobs)
    assert out.diff == "" and [f.path for f in out.files] == ["pkg/big.py"]
    assert out.files[0].edits == 2_000 and "diff_over_reply_size" in out.causes
    assert reply_chars(out.model_dump(mode="json")) <= MCP_REPLY_MAX_CHARS


def test_a_later_page_of_many_small_files_stays_under_the_reply_size() -> None:
    files, blobs = zip(*(_file(f"pkg/m{i:04}.py", 1) for i in range(1_500)), strict=True)
    plan = Plan(
        verdict="complete",
        causes=(),
        as_of="a" * 40,
        target=_target(),
        files=files,
        edits_count=1_500,
    )
    out = _page(plan, {k: v for b in blobs for k, v in b.items()}, offset=100)
    assert out.files and out.next_offset is not None
    assert reply_chars(out.model_dump(mode="json")) <= MCP_REPLY_MAX_CHARS


def test_next_steps_hold_one_entry_per_cause() -> None:
    sites = tuple((f"a.py:{i}:x", "dynamic_dispatch") for i in range(1, 30))
    plan = Plan(
        verdict="review_unresolved",
        causes=("dynamic_dispatch",),
        as_of="a" * 40,
        target=_target(),
        unresolved=sites,
        unresolved_count=len(sites),
    )
    out = _page(plan, {})
    assert list(out.next_steps) == ["dynamic_dispatch"]
    assert all(set(u.model_dump()) == {"site", "cause"} for u in out.unresolved)


def test_patch_command_only_where_a_diff_is_carried() -> None:
    edited, blobs = _file("pkg/models.py", 1)
    for verdict, carried in [("capped", False), ("shadowing", False), ("complete", True)]:
        plan = Plan(verdict=verdict, causes=(), as_of="a" * 40, target=_target(), files=(edited,))
        assert bool(_page(plan, blobs).patch_command) is carried, verdict
    unparsed = assemble.unparsed_definition(["pkg/models.py"], "a" * 40, _target())
    assert unparsed.verdict == "review_unresolved" and not unparsed.files
    assert _page(unparsed, {}).patch_command == ""
