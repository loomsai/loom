"""A full `loom code backfill` of a namespace indexed at another commit, against a live
ClickHouse and a real git repository: the run that writes the commit as the watermark
tombstones the rows of the files that commit does not have, and keeps a file outside
the entry's path prefixes that the commit still has: the backfill leaves that file to a
worker's ingest pass, whose retirement scan reads the live rows with `live_paths_page`
and tombstones it.

The command's body runs in-process on the test's connection; skips without
LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("backfillgone")

_KEEP = """def kept():
    return removed()
"""
_GONE = """def removed():
    return 1


class Retired:
    def read(self):
        return removed()
"""
_TOOL = """def tool():
    return 2
"""


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(root: Path, files: dict[str, str | None]) -> str:
    """Write (or, for None, remove) `files` and commit them; the commit's sha."""
    for path, text in files.items():
        if text is None:
            _git(root, "rm", "-q", path)
            continue
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
        _git(root, "add", path)
    _git(root, "commit", "-q", "-m", "change")
    return _git(root, "rev-parse", "HEAD")


async def _backfill(monkeypatch: Any, cfg: Any, commit: str) -> int:
    """`loom code backfill --commit <commit> --no-fetch --phase index` for `cfg`."""
    from server.cli import code_backfill

    async def _nothing(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(code_backfill, "_repo_cfg", lambda _args: cfg)
    # The test holds the connection, and the operator's pass row is not its subject.
    monkeypatch.setattr(code_backfill, "connect_code_plane", _nothing)
    monkeypatch.setattr(code_backfill, "_record_manual_pass", _nothing)
    args = argparse.Namespace(
        org=cfg.org,
        namespace=cfg.namespace,
        phase="index",
        embed=False,
        commit=commit,
        no_fetch=True,
        paths_file="",
        limit=0,
        concurrency=2,
        workers=1,
        edges_second_pass=False,
        no_edges_second_pass=False,
        dialect_folder_pass=False,
        embedding_model_suffix="",
    )
    return await code_backfill._backfill(args)


async def test_a_full_backfill_at_another_commit_retires_the_files_it_lacks(
    ch_client, tmp_path, monkeypatch
) -> None:
    from server.code.domain.index.repos import RepoConfig
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.embedder import get_embedder

    await get_client().connect()
    root = tmp_path / "widgets"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "it@example.com")
    _git(root, "config", "user.name", "it")
    first = _commit(root, {"src/keep.py": _KEEP, "src/gone.py": _GONE, "tools/tool.py": _TOOL})
    second = _commit(root, {"src/gone.py": None, "src/keep.py": _KEEP.replace("removed()", "1")})
    ns = f"code-gone-{os.urandom(3).hex()}"

    def entry(*prefixes: str) -> RepoConfig:
        return RepoConfig(
            org=ORG,
            namespace=ns,
            repo="acme/widgets",
            git_dir=str(root / ".git"),
            git_remote="https://github.com/acme/widgets.git",
            git_branch="main",
            path_prefixes=prefixes,
            github_token="",
        )

    repo = CodeRepo()
    model = get_embedder().model_name

    assert await _backfill(monkeypatch, entry(""), first) == 0
    assert await repo.get_state(ORG, ns, "git_head") == first
    [live] = await repo.live_files_for_path(ORG, ns, "src/gone.py")
    assert await repo.live_chunks_for_path(ORG, ns, "src/gone.py", model)
    assert await repo.live_symbols_for_path(ORG, ns, "src/gone.py", "treesitter")
    assert await repo.live_files_for_path(ORG, ns, "tools/tool.py")

    # The entry now indexes src/ only; the second commit has no src/gone.py.
    assert await _backfill(monkeypatch, entry("src/"), second) == 0
    assert await repo.get_state(ORG, ns, "git_head") == second
    assert await repo.live_files_for_path(ORG, ns, "src/gone.py") == []
    assert await repo.live_chunks_for_path(ORG, ns, "src/gone.py", model) == []
    assert await repo.live_symbols_for_path(ORG, ns, "src/gone.py", "treesitter") == []
    assert await repo.live_edges_for_path(ORG, ns, "src/gone.py", "treesitter") == []
    # the tombstone is the file's own row, as the first backfill wrote it
    [tombstone] = await get_client().query_all(
        """
        SELECT * FROM loom.code_files FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND path = {path:String}
        """,
        {"org": ORG, "ns": ns, "path": "src/gone.py"},
    )
    assert tombstone["tombstoned_at"] is not None
    changed = {"tombstoned_at", "created_at", "version"}
    assert {k: v for k, v in tombstone.items() if k not in changed} == {
        k: v for k, v in live.items() if k not in changed
    }
    # the files the second commit has are live: the indexed one at that commit, and the
    # one outside the prefixes as the first backfill left it, for the worker to retire
    assert {path: commit for path, commit, _blob in await repo.file_identities(ORG, ns)} == {
        "src/keep.py": second,
        "tools/tool.py": first,
    }
    # the retirement's paged read sees the same live rows, in order of path, a page at a time
    assert await repo.live_paths_page(ORG, ns, "", 1) == ["src/keep.py"]
    assert await repo.live_paths_page(ORG, ns, "src/keep.py", 1) == ["tools/tool.py"]
    assert await repo.live_paths_page(ORG, ns, "tools/tool.py", 1) == []
    assert await repo.live_paths_page(ORG, ns, "", 10) == ["src/keep.py", "tools/tool.py"]
