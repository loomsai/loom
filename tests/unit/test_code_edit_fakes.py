"""`EditRepo` answers the reads `code.edit_context` makes from its rows and records them."""

from __future__ import annotations

import asyncio

from tests.unit.code_edit_fakes import GET_IN_X, EditRepo, edit_row


def test_a_name_matches_its_bare_spelling_in_the_path_asked() -> None:
    other = edit_row("get-y", "pkg.a.y::Reader::get", "pkg/a/y.py")
    repo = EditRepo([GET_IN_X, other])
    assert asyncio.run(repo.symbols_by_name("o", "n", "Reader.get")) == [GET_IN_X, other]
    assert asyncio.run(repo.symbols_by_name("o", "n", "get", path="pkg/a/y.py")) == [other]
    assert repo.lookups == ["Reader.get", "get"]


def test_a_file_read_is_recorded_and_answers_its_rows() -> None:
    repo = EditRepo([GET_IN_X])
    assert asyncio.run(repo.functions_for_paths("o", "n", ["pkg/a/x.py", "b.py"])) == [GET_IN_X]
    assert repo.file_reads == ["pkg/a/x.py", "b.py"]
    assert asyncio.run(repo.paths_by_suffix("o", "n", ["x.py"])) == {"x.py": ["pkg/a/x.py"]}


def test_a_held_file_answers_its_recorded_language() -> None:
    repo = EditRepo([GET_IN_X], langs={"deploy/t.yaml": "gotemplate"})
    rows = asyncio.run(repo.file_rows_for_paths("o", "n", ["pkg/a/x.py", "deploy/t.yaml", "b.py"]))
    assert rows == {"pkg/a/x.py": {"lang": "python"}, "deploy/t.yaml": {"lang": "gotemplate"}}
