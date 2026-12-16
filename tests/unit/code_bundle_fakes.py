"""A fake code index for `code.read` with `prefix`: one namespace's indexed rows, the
blobs its mirror holds and its call sites, the repository reads a bundle and a count make
over them, a commit-cache store, and `install(...)`, which routes the handler to them."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.code.api.models_read import CodeReadInput, CodeReadOutput
from server.code.app import commit_cache, read, read_bundle
from server.code.app.index import gitrepo
from server.code.domain import bundle
from server.code.domain.extract.lang_reference import REFERENCE_LANG
from server.code.domain.git_blob import blob_sha
from server.observability import invocation

HEAD = "c" * 40
GIT_DIR = "/srv/mirror.git"


@dataclass
class World:
    """The indexed rows of one namespace, the blobs its mirror holds, and call sites."""

    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    symbols: list[dict[str, Any]] = field(default_factory=list)
    calls: dict[str, int] = field(default_factory=dict)  # symbol id -> call sites
    blobs: dict[str, bytes] = field(default_factory=dict)
    mirror: bool = True
    fan_in_error: Exception | None = None  # what every caller read raises
    updated_at: str = "1"
    file_reads: int = 0
    indexed: list[tuple[str, ...]] = field(default_factory=list)  # each read's `indexed`
    outline_rows: int = 0  # declaration rows read
    blob_reads: list[list[str]] = field(default_factory=list)
    caller_reads: list[dict[str, str]] = field(default_factory=list)  # each caller_counts arg

    def add(
        self,
        path: str,
        text: str | bytes,
        *,
        units: Sequence[tuple[str, int, int]] = (),
        fan_in: dict[str, int] | None = None,
        lang: str = "python",
        chunks: int = 1,
        declarations: int | None = None,  # the row's symbol_count; default, its units
        stored: bool = True,
    ) -> str:
        raw = text.encode() if isinstance(text, str) else text
        blob = blob_sha(raw)
        self.files[path] = {
            "path": path,
            "lang": lang,
            "size_bytes": len(raw),
            "loc": raw.count(b"\n") + (not raw.endswith(b"\n")),
            "chunk_count": chunks,
            "symbol_count": len(units) if declarations is None else declarations,
            "blob_sha": blob,
        }
        if stored:
            self.blobs[blob] = raw
        for name, start, end in units:
            sid = f"py:{path}:{name}"
            self.symbols.append(
                {
                    "symbol_id": sid,
                    "qualified_name": name,
                    "name": name.rsplit(".", 1)[-1],
                    "signature": "(x)",
                    "path": path,
                    "start_line": start,
                    "end_line": end,
                    "tier": "parser",
                    "kind": "function",
                }
            )
            self.calls[sid] = (fan_in or {}).get(name, 0)
        return blob


def py_file(
    names: list[str], *, body: int = 3, width: int = 20, fill: str = "v"
) -> tuple[str, list[tuple[str, int, int]]]:
    """A Python module of one function per name, each `body` lines of `width` fill, and
    each function's (name, start line, end line) for `World.add`."""
    lines: list[str] = []
    units: list[tuple[str, int, int]] = []
    for n in names:
        start = len(lines) + 1
        lines.append(f"def {n}(x):")
        lines.extend(f"    y = '{fill * width}'  # {i}" for i in range(body))
        lines.append("    return y")
        units.append((n, start, len(lines)))
    return "\n".join(lines) + "\n", units


class FakeRepo:
    """The repository reads a bundle and a count make, answered from a `World`."""

    def __init__(self, world: World) -> None:
        self.w = world

    def _state(self) -> dict[str, dict[str, Any]]:
        return {"git_head": {"value": HEAD, "detail": "", "updated_at": self.w.updated_at}}

    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
        return self._state()

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return HEAD if key == "git_head" else ""

    def _live(self, prefix: str) -> list[dict[str, Any]]:
        return sorted(
            (f for p, f in self.w.files.items() if p.startswith(prefix)),
            key=lambda f: (f["lang"] == REFERENCE_LANG, f["path"]),
        )

    async def files_under_prefix(
        self, org: str, ns: str, *, prefix: str, indexed: tuple[str, ...], limit: int
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        self.w.file_reads += 1
        self.w.indexed.append(indexed)
        rows = self._live(prefix)
        totals = {
            "scope_files": sum(f["lang"] != REFERENCE_LANG for f in rows),
            "expected_output_files": sum(f["lang"] == REFERENCE_LANG for f in rows),
        }
        keys = ("path", "size_bytes", "loc", "chunk_count", "symbol_count", "blob_sha")
        files = [{k: f[k] for k in keys} for f in rows[:limit] if f["lang"] != REFERENCE_LANG]
        return files, totals

    async def outline_rows_for_paths(
        self, org: str, ns: str, paths: list[str], *, kinds: tuple[str, ...], max_rows: int
    ) -> tuple[dict[str, list[dict[str, Any]]], str]:
        # As the store: in path and source order, the path of the last row a full cap
        # returns named as capped.
        wanted = set(paths)
        rows = [
            dict(s)
            for s in sorted(self.w.symbols, key=lambda s: (s["path"], s["start_line"]))
            if s["path"] in wanted and s["kind"] in kinds
        ][:max_rows]
        self.w.outline_rows += len(rows)
        out: dict[str, list[dict[str, Any]]] = {}
        for s in rows:
            out.setdefault(s["path"], []).append(s)
        return out, rows[-1]["path"] if len(rows) == max_rows else ""

    async def caller_counts(
        self, org: str, ns: str, definitions: dict[str, str]
    ) -> dict[str, dict[str, int]]:
        self.w.caller_reads.append(dict(definitions))
        if self.w.fan_in_error is not None:
            raise self.w.fan_in_error
        out: dict[str, dict[str, int]] = {}
        for sid, key in definitions.items():
            row = out.setdefault(key, {"call_sites": 0, "registration": 0})
            row["call_sites"] += self.w.calls.get(sid, 0)
        return out

    async def prefix_token_counts(
        self,
        org: str,
        ns: str,
        *,
        prefix: str,
        base: str,
        indexed: tuple[str, ...],
        max_file_bytes: int,
        limit: int = 200,
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        self.w.indexed.append(indexed)
        sums: dict[str, list[int]] = {}
        # As the statement: under the entry's indexed prefixes, none being the whole tree.
        sources = [
            f
            for f in self._live(prefix)
            if f["lang"] != REFERENCE_LANG
            and (not indexed or any(f["path"].startswith(p) for p in indexed))
        ]
        # As the statement: no blob id, past the cap, a notebook (any case), or declared
        # without its text.
        unreadable = [
            f
            for f in sources
            if not f["blob_sha"]
            or f["size_bytes"] > max_file_bytes
            or f["path"].lower().endswith(".ipynb")
            or bundle.declared_only(f["chunk_count"], f["symbol_count"], f["size_bytes"])
        ]
        for f in sources:
            row = sums.setdefault(bundle.child_of(base, f["path"]), [0, 0])
            row[0] += 1
            row[1] += bundle.file_cost_estimate(f["path"], f["size_bytes"])
        children = sorted(
            ({"dir": d, "files": n, "tokens": t} for d, (n, t) in sums.items()),
            key=lambda c: (-c["tokens"], c["dir"]),
        )
        totals = {
            "scope_files": sum(c["files"] for c in children),
            "scope_tokens": sum(c["tokens"] for c in children),
            "widest_path": max((bundle.escaped_len(f["path"]) for f in sources), default=0),
            "unreadable_files": len(unreadable),
            "children_total": len(children),
        }
        return children[:limit], totals


class Store:
    """The commit-cache table: a payload per (org, namespace, key, commit)."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str, str], str] = {}

    async def commit_cache_row(self, org: str, ns: str, key: str, *, commit: str) -> str | None:
        return self.rows.get((org, ns, key, commit))

    async def insert_commit_cache_row(
        self, org: str, ns: str, key: str, *, commit: str, kind: str, payload: str
    ) -> None:
        self.rows[(org, ns, key, commit)] = payload


@dataclass
class Env:
    """An installed fake: its world, its commit-cache store, the traces the handler
    scheduled, and `call(...)`, one `code.read` over HTTP or MCP."""

    world: World
    store: Store
    traces: list[dict[str, Any]]

    def call(self, *, mcp: bool = False, **args: Any) -> CodeReadOutput:
        return asyncio.run(self.acall(mcp=mcp, **args))

    async def acall(self, *, mcp: bool = False, **args: Any) -> CodeReadOutput:
        with invocation.bind({"transport": "mcp"} if mcp else {}):
            return await read.handle_code_read(CodeReadInput(org="org", namespace="ns", **args))


def install(monkeypatch: pytest.MonkeyPatch, world: World) -> Env:
    """Route `code.read` to `world`: its index rows, its mirror's blobs (a mirror at
    GIT_DIR unless `world.mirror` is false), a fresh index at HEAD and an empty cache."""
    store = Store()
    traces: list[dict[str, Any]] = []

    async def as_of(*_a: Any) -> dict[str, Any]:
        return {"commit": HEAD, "branch": "main", "status": "fresh"}

    async def present(_cfg: Any) -> str:
        return GIT_DIR if world.mirror else ""

    async def history(_cfg: Any, **_k: Any) -> tuple[str, str]:
        return "", "no mirror of this repository on this server"

    async def blobs(
        git_dir: str, oids: Sequence[str], *, max_bytes_each: int, max_total: int
    ) -> dict[str, bytes | None]:
        # As `gitrepo.read_blobs`: the first blob past a cap ends the read.
        assert git_dir == GIT_DIR
        world.blob_reads.append(list(oids))
        out: dict[str, bytes | None] = dict.fromkeys(oids)
        spent = 0
        for o in oids:
            if (raw := world.blobs.get(o)) is None:
                continue
            if len(raw) > max_bytes_each or spent + len(raw) > max_total:
                break
            out[o], spent = raw, spent + len(raw)
        return out

    monkeypatch.setattr(read, "require_code_intel", lambda: None)
    monkeypatch.setattr(read, "resolve_code_identity", lambda org, ns: (org, ns))
    monkeypatch.setattr(read_bundle, "CodeRepo", lambda: FakeRepo(world))
    monkeypatch.setattr(read_bundle, "repo_for_namespace", lambda *_: None)
    monkeypatch.setattr(read_bundle, "index_as_of", as_of)
    monkeypatch.setattr(read_bundle, "present_dir", present)
    monkeypatch.setattr(read_bundle, "history_dir", history)
    monkeypatch.setattr(read_bundle, "schedule_code_trace", lambda **row: traces.append(row))
    monkeypatch.setattr(gitrepo, "read_blobs", blobs)
    monkeypatch.setattr(commit_cache, "CodeRepo", lambda: store)
    read_bundle._BUNDLE_L1.clear()
    read_bundle._COUNT_L1.clear()
    return Env(world, store, traces)
