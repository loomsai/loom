"""`loom code describe --prefix` describes one area of the repository.

The PageRank ranking is read within the prefix, the files under it that have
no file summary yet follow in path order, and `--top-pct` cuts that list;
without `--prefix` the selection is unchanged. The prefix ends on a path
boundary: `src/auth` and `src/auth/` both mean the directory, never
`src/authorship.py`.
"""

from __future__ import annotations

import argparse
import asyncio
from typing import Any
from unittest.mock import patch

from server.cli import code_maintenance as cm

RANKED = [
    "src/core/a.py",
    "src/auth/login.py",
    "src/auth/token.py",
    "docs/x.py",
    "src/authorship.py",
]
LIVE = ["src/auth/login.py", "src/auth/session.py", "src/auth/token.py", "src/authorship.py"]


class _Repo:
    def __init__(self, live: list[str], ranked: list[str] | None = None) -> None:
        self.live = live
        self.ranked = RANKED if ranked is None else ranked
        self.prefixes: list[str] = []
        self.described: list[str] = []

    async def top_summaries(
        self, _org: str, _ns: str, _model: str, *, module_prefix: str = "", limit: int = 40
    ) -> list[dict[str, Any]]:
        self.prefixes.append(module_prefix)
        return [{"scope_path": p} for p in self.ranked if p.startswith(module_prefix)]

    async def live_paths_under(
        self, _org: str, _ns: str, prefix: str, limit: int = 64
    ) -> list[str]:
        return [p for p in self.live if p.startswith(prefix)]

    async def live_chunks_for_path(self, _org: str, _ns: str, path: str, _m: str) -> list[Any]:
        self.described.append(path)
        return []  # nothing pending: the selection is what this test reads


class _Embedder:
    model_name = "m"


def _run(live: list[str] | None = None, *, ranked: list[str] | None = None, **kw: Any) -> _Repo:
    repo = _Repo(LIVE if live is None else live, ranked)
    args = argparse.Namespace(
        top_pct=100.0,
        suffix="",
        prefix="",
        concurrency=2,
        limit=0,
        max_usd=0.0,
        org="o",
        namespace="n",
    )
    for k, v in kw.items():
        setattr(args, k, v)

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    with (
        patch.object(cm, "connect_code_plane", _noop),
        patch.object(cm, "_identity", lambda _a: ("o", "n")),
        patch.object(cm, "_compact_after_bulk", _noop),
        patch.object(cm, "_note", lambda **_: None),
        patch.object(cm, "_unpriced_under_cap", lambda *_: []),
        patch("server.code.store.index.CodeRepo", lambda: repo),
        patch("server.core.ch.get_client", lambda: None),
        patch("server.embedding.embedder.get_embedder", _Embedder),
        patch("server.llm.client.get_llm_client", lambda: _Llm()),
        patch("server.llm.client.llm_is_fake", lambda: False),
    ):
        assert asyncio.run(cm._describe(args)) == 0
    return repo


class _Llm:
    model = "priced"


AREA = ["src/auth/login.py", "src/auth/session.py", "src/auth/token.py"]


def test_prefix_ranks_within_the_area_then_adds_its_unsummarized_files() -> None:
    repo = _run(prefix="src/auth/")
    assert repo.prefixes == ["src/auth/"]
    assert sorted(repo.described) == AREA


def test_prefix_without_a_trailing_slash_is_the_same_directory() -> None:
    repo = _run(prefix="src/auth")
    assert repo.prefixes == ["src/auth/"]
    assert sorted(repo.described) == AREA


def test_prefix_never_matches_a_sibling_that_shares_its_leading_characters() -> None:
    for spelling in ("src/auth", "src/auth/"):
        repo = _run(prefix=spelling)
        assert "src/authorship.py" not in repo.described


def test_top_pct_cuts_the_area_list_ranked_files_first() -> None:
    repo = _run(prefix="src/auth/", top_pct=50.0)
    assert repo.described == ["src/auth/login.py"]


def test_without_a_prefix_the_ranking_alone_is_cut() -> None:
    repo = _run(top_pct=50.0)
    assert repo.prefixes == [""]
    assert sorted(repo.described) == ["src/auth/login.py", "src/core/a.py"]


def test_prefix_composes_with_suffix_and_a_spend_cap() -> None:
    live = [*LIVE, "src/auth/notes.md"]
    repo = _run(live=live, prefix="src/auth", suffix=".py", max_usd=5.0)
    assert sorted(repo.described) == AREA


def test_top_pct_does_not_spend_the_slice_on_a_deleted_rank_card() -> None:
    # a delete tombstones a file and its chunks but can leave its rank card in
    # code_summaries: with a dead card first and one live file under the prefix,
    # --top-pct 50 must describe the LIVE file, not the dead one.
    dead = "src/auth/deleted.py"
    live_file = "src/auth/keep.py"
    repo = _run(
        live=[live_file],
        ranked=[dead, live_file],
        prefix="src/auth/",
        top_pct=50.0,
    )
    assert repo.described == [live_file]
    assert dead not in repo.described
