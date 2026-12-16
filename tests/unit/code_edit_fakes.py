"""A fake code repository and a `code.edit_context` runner over it, shared by the
edit-context unit tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest

from server.code.api.models_symbol import CodeEditContextInput, CodeSymbolOutput
from server.observability import degradations
from server.settings import settings


def code_plane_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the code plane on, under org `o` and namespace `n`."""
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "n")


def edit_row(
    symbol_id: str,
    qualified_name: str,
    path: str,
    tier: str = "treesitter",
    *,
    start_line: int = 10,
    end_line: int = 20,
) -> dict[str, Any]:
    """An indexed method row spanning `start_line` to `end_line` of `path`."""
    return {
        "symbol_id": symbol_id,
        "qualified_name": qualified_name,
        "name": qualified_name.rsplit("::", 1)[-1],
        "signature": f"def {qualified_name.rsplit('::', 1)[-1]}(self)",
        "path": path,
        "start_line": start_line,
        "end_line": end_line,
        "tier": tier,
        "kind": "method",
    }


GET_IN_X = edit_row("get-x", "pkg.a.x::Reader::get", "pkg/a/x.py")


class EditRepo:
    """The code repository reads `code.edit_context` makes, answered from `rows` and the
    file languages `langs` names, and the files `errored` names, whose last ingest failed
    and recorded no language; it records the names looked up, the bodies read and the
    files whose definitions were read, and the trace rows the call scheduled."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        langs: dict[str, str] | None = None,
        errored: tuple[str, ...] = (),
    ) -> None:
        self.rows = rows
        self.langs = langs or {}  # a file's recorded language where its path does not say it
        self.errored = errored
        self.lookups: list[str] = []
        self.bodies: list[str] = []
        self.file_reads: list[str] = []
        self.traces: list[dict[str, Any]] = []

    async def symbols_by_name(
        self, org: str, ns: str, name: str, *, limit: int = 50, path: str = ""
    ) -> list[dict[str, Any]]:
        self.lookups.append(name)
        bare = name.replace(".", "::").rsplit("::", 1)[-1]
        return [r for r in self.rows if r["name"] == bare and path in ("", r["path"])]

    async def functions_for_paths(
        self, org: str, ns: str, paths: list[str], **_kw: Any
    ) -> list[dict[str, Any]]:
        self.file_reads.extend(paths)
        return [r for r in self.rows if r["path"] in paths]

    async def file_rows_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, dict[str, Any]]:
        from server.code.app.index.ingest_parse import detect_lang

        held = {r["path"] for r in self.rows} | set(self.langs)
        out = {p: {"lang": self.langs.get(p) or detect_lang(p, b"")} for p in paths if p in held}
        for p in set(paths) & set(self.errored):
            out[p] = {"lang": "", "index_error": "skipped: over the size cap"}
        return out

    async def paths_by_suffix(
        self, org: str, ns: str, suffixes: list[str], **_kw: Any
    ) -> dict[str, list[str]]:
        return {s: [r["path"] for r in self.rows if r["path"].endswith(f"/{s}")] for s in suffixes}

    async def symbols_fuzzy(
        self, org: str, ns: str, needle: str, **_kw: Any
    ) -> list[dict[str, Any]]:
        return []

    async def outline_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        return []

    async def grep_chunks(
        self, org: str, ns: str, pattern: str, **_kw: Any
    ) -> list[dict[str, Any]]:
        return []

    async def test_map_for(
        self, org: str, ns: str, paths: list[str], **_kw: Any
    ) -> list[dict[str, Any]]:
        return []

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return {}


def run_edit_context(
    repo: EditRepo, after: Callable[[], None] | None = None, **fields: Any
) -> CodeSymbolOutput:
    """`code.edit_context` over `repo`; `after()` runs in the same loop once it answers or
    fails, before the loop's shutdown cancels what the call left running."""
    from server.code.app.symbol import outline
    from server.code.app.symbol import symbol as h

    async def body(r: Any, org: str, ns: str, sym: dict[str, Any]) -> str:
        repo.bodies.append(sym["symbol_id"])
        return f"<body {sym['symbol_id']}>"

    async def go() -> CodeSymbolOutput:
        degradations.begin()
        with (
            patch.object(h, "CodeRepo", return_value=repo),
            patch.object(h, "symbol_body", new=body),
            patch.object(outline, "symbol_body", new=body),
            patch.object(h, "schedule_code_trace", new=lambda **k: repo.traces.append(k)),
        ):
            try:
                return await h.handle_code_edit_context(
                    CodeEditContextInput(
                        include_lessons=False, include_related_source=False, **fields
                    )
                )
            finally:
                if after is not None:
                    await asyncio.sleep(0)
                    after()

    return asyncio.run(go())
