"""A file's definitions with their signatures, as a code ref's resolution reads them: the
store reads each row's signature cut at 500 characters, in line order across statements,
and `indexed_file_definitions` joins a name's overloads in that order."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app import memory_links
from server.code.store.index.repo import CodeRepo
from server.core.ch_params import chunks
from tests.unit.ch_fake import RecordingCH


def _row(qualified_name: str, start: int, signature: str) -> dict[str, Any]:
    return {
        "qualified_name": qualified_name,
        "symbol_id": f"{qualified_name}@{start}",
        "name": qualified_name.rpartition(".")[2],
        "kind": "function",
        "path": "m.py",
        "start_line": start,
        "end_line": start + 2,
        "signature": signature,
    }


async def test_the_store_reads_signatures_cut_in_line_order() -> None:
    ch = RecordingCH()
    answers = iter([[_row("b", 30, "def b()")], [_row("a", 10, "def a()")]])
    ch.on("FROM loom.code_symbols FINAL", lambda _sql, _params: next(answers))
    # Two statements: one name more than one form field holds.
    many = [f"n{i:06d}" for i in range(200_000)]
    names = many[: len(next(chunks(many))) + 1]
    rows = await CodeRepo(ch).file_parser_definitions(  # type: ignore[arg-type]
        "acme", "code-x", "m.py", names=names, qualified_names=[]
    )
    assert [r["qualified_name"] for r in rows] == ["a", "b"]
    [statement, _] = ch.statements("FROM loom.code_symbols FINAL")
    assert "leftUTF8(signature, 500) AS signature" in statement.sql


async def test_overloads_join_their_signatures_in_line_order_cut_at_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().install(monkeypatch)
    rows = [
        _row("Parser.parse", 10, "def parse(self, text: str)"),
        _row("Parser.parse", 20, "def parse(self, data: bytes)"),
        _row("Parser.close", 30, "x" * 600),
    ]
    ch.on("FROM loom.code_symbols FINAL", rows)
    found = await memory_links.indexed_file_definitions(
        "acme", "code-x", "m.py", names=["parse", "close"], qualified_names=[]
    )
    assert [(d.qualified_name, d.start_line, d.end_line, s) for d, s in found] == [
        ("Parser.parse", 10, 22, "def parse(self, text: str)\ndef parse(self, data: bytes)"),
        ("Parser.close", 30, 32, "x" * memory_links.SIGNATURE_CHARS),
    ]
    # The candidates read alone answers the same definitions.
    assert await memory_links.file_candidates(
        "acme", "code-x", "m.py", names=["parse", "close"], qualified_names=[]
    ) == [d for d, _ in found]
