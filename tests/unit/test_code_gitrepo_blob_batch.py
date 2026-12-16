"""`blob_meta_at` on a real repository: one batch, sizes as git gives them, and paths a
batch line cannot name left out."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

from server.code.app.index import gitrepo
from server.code.domain.git_blob import blob_sha

_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_NOSYSTEM": "1",
    "PATH": os.environ["PATH"],
}
FILES = {
    "a.py": b"x = 1\n",
    "dir/b c.py": b"y = 2\n",
    "bin/blob.dat": b"\x00\xff\r\n\x00",
}


def _repo(root: Path) -> tuple[str, str]:
    def git(*args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, env={**_ENV, "HOME": str(root)}
        )
        assert done.returncode == 0, done.stderr.decode()
        return done.stdout.decode()

    git("init", "-q")
    for path, data in FILES.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    git("add", "--", *FILES)
    git("commit", "-qm", "fixture")
    return str(root / ".git"), git("rev-parse", "HEAD").strip()


def test_blob_meta_gives_each_blob_its_id_and_size(tmp_path: Path) -> None:
    git_dir, head = _repo(tmp_path)
    asked = [*FILES, "missing.py", "dir", "./a.py", "../a.py", "line\nbreak.py"]
    got = asyncio.run(gitrepo.blob_meta_at(git_dir, head, asked))
    assert got == {path: (blob_sha(data), len(data)) for path, data in FILES.items()}


def test_blob_meta_of_no_path_runs_no_git(tmp_path: Path) -> None:
    assert asyncio.run(gitrepo.blob_meta_at(str(tmp_path), "HEAD", ["./x.py"])) == {}
