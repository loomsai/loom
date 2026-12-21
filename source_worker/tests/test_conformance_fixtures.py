"""The fixtures a spec pins: their digest, which names and bytes move and nothing else
does, and the bounds and layout the harness refuses them past."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest
from loom_source_worker.conformance.fixtures import (
    FIXTURE_FILE_BYTES_MAX,
    FIXTURE_FILES_MAX,
    FixtureRefused,
    fixtures_digest,
    load_fixtures,
)
from loom_source_worker.mapping import load
from loom_source_worker.readers.mcp_mapped import MappedReader

_PAIR = Path(__file__).parent / "fixtures" / "conformance" / "listing" / "meets" / "fixtures"


def _written(directory: Path, files: dict[str, bytes]) -> Path:
    for name, data in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return directory


def _refused(directory: Path) -> str:
    with pytest.raises(FixtureRefused) as refused:
        fixtures_digest(directory)
    return refused.value.rule


def test_the_digest_follows_names_and_bytes_only(tmp_path: Path) -> None:
    files = {"manifest.json": b"{}", "e0/a.json": b"[1]", "e0/b.json": b"[2]", "e1/c.json": b"3"}
    one = _written(tmp_path / "one", files)
    two = _written(tmp_path / "two", dict(reversed(files.items())))
    os.utime(two / "e0" / "a.json", (1_000_000, 1_000_000))
    (two / "e1" / "c.json").chmod(0o600)
    assert fixtures_digest(one) == fixtures_digest(two)

    (two / "e0" / "b.json").write_bytes(b"[3]")
    assert fixtures_digest(one) != fixtures_digest(two)
    (two / "e0" / "b.json").write_bytes(b"[2]")
    (two / "e0" / "b.json").rename(two / "e0" / "d.json")
    assert fixtures_digest(one) != fixtures_digest(two)


def test_a_symlink_anywhere_is_refused(tmp_path: Path) -> None:
    directory = _written(tmp_path / "fixtures", {"manifest.json": b"{}", "e0/a.json": b"{}"})
    (directory / "e0" / "b.json").symlink_to(directory / "e0" / "a.json")
    assert _refused(directory) == "symlink"
    linked = tmp_path / "linked"
    linked.symlink_to(directory, target_is_directory=True)
    (directory / "e0" / "b.json").unlink()
    assert _refused(linked) == "symlink"


def test_too_many_files_are_refused(tmp_path: Path) -> None:
    files = {f"e0/{n:04}.json": b"{}" for n in range(FIXTURE_FILES_MAX)}
    directory = _written(tmp_path / "fixtures", files)
    fixtures_digest(directory)
    (directory / "manifest.json").write_bytes(b"{}")
    assert _refused(directory) == "too_many"


def test_a_file_too_large_is_refused(tmp_path: Path) -> None:
    directory = _written(tmp_path / "fixtures", {"e0/big.json": b"x" * FIXTURE_FILE_BYTES_MAX})
    fixtures_digest(directory)
    (directory / "e0" / "big.json").write_bytes(b"x" * (FIXTURE_FILE_BYTES_MAX + 1))
    assert _refused(directory) == "too_large"


def test_fixtures_that_are_absent_are_refused(tmp_path: Path) -> None:
    assert _refused(tmp_path / "absent") == "missing"
    (tmp_path / "file").write_bytes(b"{}")
    assert _refused(tmp_path / "file") == "missing"


def test_a_manifest_with_an_unknown_key_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "fixtures"
    shutil.copytree(_PAIR, directory)
    loaded = load_fixtures(directory, sha256=fixtures_digest(directory))
    assert (loaded.name, len(loaded.epochs)) == ("fixtures", 1)

    manifest = json.loads((directory / "manifest.json").read_text())
    manifest["expect"]["pages"] = 3
    (directory / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(FixtureRefused) as refused:
        load_fixtures(directory, sha256=fixtures_digest(directory))
    assert refused.value.rule == "manifest"


def test_fixtures_off_their_digest_are_refused_before_they_are_read(tmp_path: Path) -> None:
    directory = tmp_path / "fixtures"
    shutil.copytree(_PAIR, directory)
    pinned = fixtures_digest(directory)
    (directory / "manifest.json").write_text("not json")
    with pytest.raises(FixtureRefused) as refused:
        load_fixtures(directory, sha256=pinned)
    assert refused.value.rule == "digest"


@pytest.mark.parametrize(
    "exchange",
    [
        {"request": {"method": "GET", "path": "/a"}},
        {"request": {"method": "GET", "path": "/a"}, "response": {"status": "200"}},
        {"request": {"method": "GET", "path": "/a"}, "response": {"status": 200, "body": 1}},
    ],
)
def test_an_exchange_that_is_not_one_is_refused(tmp_path: Path, exchange: object) -> None:
    manifest = {"version": 1, "transport": "http", "epochs": ["e0"], "expect": {}}
    directory = _written(
        tmp_path / "fixtures",
        {
            "manifest.json": json.dumps(manifest).encode(),
            "e0/a.json": json.dumps(exchange).encode(),
        },
    )
    with pytest.raises(FixtureRefused) as refused:
        load_fixtures(directory, sha256=fixtures_digest(directory))
    assert refused.value.rule == "manifest"


async def test_a_recorders_epoch_replays_as_it_was_recorded(tmp_path: Path) -> None:
    """Fails when an epoch in the layout `record_mapped.py --epoch` writes is refused, or
    replays other answers than the ones recorded."""
    example = Path(__file__).parent / "fixtures" / "mapped" / "example"
    directory = tmp_path / "fixtures"
    shutil.copytree(example, directory / "e0", ignore=shutil.ignore_patterns("mapping.json"))
    manifest = {"version": 1, "transport": "mcp", "scope": "scope-0001", "epochs": ["e0"]}
    (directory / "manifest.json").write_text(json.dumps({**manifest, "expect": {}}))
    (epoch,) = load_fixtures(directory, sha256=fixtures_digest(directory)).epochs
    mapping = load((example / "mapping.json").read_bytes())
    reader = MappedReader(mapping, epoch.caller(), items=[], scope=epoch.scope)
    deadline = asyncio.get_running_loop().time() + 30
    pages = [page async for page in reader.list_since(None, full=True, deadline=deadline)]
    assert [item.id for page in pages for item in page.items] == [
        "doc-0001",
        "doc-0002",
        "doc-0003",
        "doc-0004",
    ]
    assert await reader.removed("doc-0005", deadline=deadline) == "gone"
    assert epoch.misses == 0
