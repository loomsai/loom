"""server/code/domain/git_blob.py: the blob id git computes, without git."""

from __future__ import annotations

from pathlib import Path

from server.code.domain.git_blob import blob_sha
from tests.unit.git_repo import git


def test_blob_sha_is_git_hash_object(tmp_path: Path) -> None:
    for data in (b"", b"x", b"a\r\nb\r\n", "é\n".encode(), bytes(range(256))):
        (tmp_path / "f").write_bytes(data)
        # --no-filters: the raw bytes, whatever the host's autocrlf says.
        assert blob_sha(data) == git(tmp_path, "hash-object", "--no-filters", "--", "f").strip()
