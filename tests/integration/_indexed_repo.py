"""A git working tree indexed commit by commit, for in-process tests of what reads the
code index: `Repo` makes commits, `index_commit` does for one commit what the ingest
worker does, and `registry_snapshot` keeps the repositories the tests configured."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any


class Repo:
    """A git working tree whose `.git` is the mirror the index reads."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True)
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "it@example.com")
        self._git("config", "user.name", "it")

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.root, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, files: dict[str, str | None], *, mv: tuple[str, str] | None = None) -> str:
        if mv:
            (self.root / mv[1]).parent.mkdir(parents=True, exist_ok=True)
            self._git("mv", *mv)
        for path, text in files.items():
            p = self.root / path
            if text is None:
                self._git("rm", "-q", path)
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
            self._git("add", path)
        self._git("commit", "-q", "-m", "change")
        return self._git("rev-parse", "HEAD")

    def file_at(self, sha: str, path: str) -> bytes | None:
        """`path` as commit `sha` holds it; None when it holds no such file."""
        done = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=self.root, capture_output=True)
        return done.stdout if done.returncode == 0 else None


async def index_commit(org: str, ns: str, repo: Repo, sha: str, paths: list[str]) -> None:
    """What the ingest worker does for one commit: re-ingest the changed paths as the
    commit holds them (a path it no longer holds is tombstoned) and advance the namespace's
    head. A commit behind the working tree is indexed as it was."""
    from server.code.app.index.ingest import ingest_file, tombstone_file
    from server.code.store.index import CodeRepo
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    code = CodeRepo()
    for path in paths:
        source = repo.file_at(sha, path)
        if source is not None:
            await ingest_file(
                code,
                org,
                ns,
                path=path,
                source=source,
                commit_sha=sha,
                embedding_model="fake-ngram-1024",
                embedder=FakeNGramEmbedder(dim=settings.embedding_dim),
            )
        else:
            await tombstone_file(code, org, ns, path=path, embedding_model="fake-ngram-1024")
    await code.set_state(org, ns, "git_head", sha)


async def registry_snapshot(**_: Any) -> list[Any]:
    """A stand-in for `repo_registry.refresh_db_repos`: the registry as the tests configured
    it. A timed read of loom.code_repos, which holds none of their entries, would replace
    them; a mentor warm-up's listing gate makes one, between tests too."""
    from server.code.domain.index.repos import registry_repos

    return registry_repos()
