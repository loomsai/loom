"""The fake code index answers a bundle's and a count's reads from its world, as the
store and the blob reader do."""

from __future__ import annotations

import asyncio

import pytest

from server.code.app.index import gitrepo
from server.code.domain.extract.lang_reference import REFERENCE_LANG
from server.code.domain.git_blob import blob_sha
from tests.unit.code_bundle_fakes import GIT_DIR, FakeRepo, World, install, py_file


def test_a_file_added_is_a_row_its_blob_and_a_symbol_per_unit() -> None:
    world = World()
    text, units = py_file(["a", "b"], body=1)
    blob = world.add("pkg/m.py", text, units=units, fan_in={"b": 3})
    assert blob == blob_sha(text.encode()) and world.blobs[blob] == text.encode()
    assert world.files["pkg/m.py"]["symbol_count"] == 2
    assert [(s["symbol_id"], s["start_line"]) for s in world.symbols] == [
        ("py:pkg/m.py:a", 1),
        ("py:pkg/m.py:b", 4),
    ]
    assert world.calls == {"py:pkg/m.py:a": 0, "py:pkg/m.py:b": 3}
    world.add("pkg/gone.py", "x = 1\n", stored=False)
    assert world.files["pkg/gone.py"]["blob_sha"] not in world.blobs


def test_the_repo_counts_call_sites_per_definition_and_records_each_read() -> None:
    world = World()
    text, units = py_file(["a", "b"])
    world.add("m.py", text, units=units, fan_in={"a": 2, "b": 5})
    repo = FakeRepo(world)
    ids = {"py:m.py:a": "m.py:1", "py:m.py:b": "m.py:1"}
    counts = asyncio.run(repo.caller_counts("org", "ns", ids))
    assert counts == {"m.py:1": {"call_sites": 7, "registration": 0}}
    assert world.caller_reads == [ids]
    world.fan_in_error = TimeoutError("caller read")
    with pytest.raises(TimeoutError):
        asyncio.run(repo.caller_counts("org", "ns", ids))


def test_the_repo_lists_files_under_a_prefix_without_the_reference_fixtures() -> None:
    world = World()
    world.add("t/b.py", "b = 1\n")
    world.add("t/a.py", "a = 1\n")
    world.add("t/expected.out", "out\n", lang=REFERENCE_LANG)
    world.add("u/c.py", "c = 1\n")
    files, totals = asyncio.run(
        FakeRepo(world).files_under_prefix("org", "ns", prefix="t/", indexed=(), limit=10)
    )
    assert [f["path"] for f in files] == ["t/a.py", "t/b.py"]
    assert totals == {"scope_files": 2, "expected_output_files": 1}
    assert world.file_reads == 1 and world.indexed == [()]


def test_outline_rows_stop_at_the_cap_and_name_the_file_they_stop_at() -> None:
    world = World()
    for name in ("a", "b"):
        text, units = py_file([f"{name}{i}" for i in range(3)])
        world.add(f"{name}.py", text, units=units)
    rows, capped = asyncio.run(
        FakeRepo(world).outline_rows_for_paths(
            "org", "ns", ["a.py", "b.py"], kinds=("function",), max_rows=4
        )
    )
    assert {p: len(r) for p, r in rows.items()} == {"a.py": 3, "b.py": 1}
    assert capped == "b.py" and world.outline_rows == 4


def test_the_installed_blob_reader_stops_at_the_first_blob_past_a_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    small, big, after = (world.add(f"{n}.py", "x" * k) for n, k in (("s", 4), ("b", 9), ("a", 1)))
    install(monkeypatch, world)
    got = asyncio.run(
        gitrepo.read_blobs(GIT_DIR, [small, big, after], max_bytes_each=8, max_total=100)
    )
    assert got == {small: b"xxxx", big: None, after: None}
    assert world.blob_reads == [[small, big, after]]
