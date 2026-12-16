"""Bounded, read-only text exports from pinned public Git trees."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import PurePosixPath

# Native repository indexing must exclude the hidden paths ordinary() refuses.
SOURCE_EXCLUDE_GLOBS = (".*", "**/.*")


def ordinary(path):
    return (
        isinstance(path, str)
        and path
        and not path.startswith("/")
        and all(
            part not in {".", ".."} and not part.startswith(".")
            for part in PurePosixPath(path).parts
        )
    )


def index_roots(roots):
    if (
        not isinstance(roots, (list, tuple))
        or not roots
        or not all(ordinary(root) and "\0" not in root for root in roots)
    ):
        raise PermissionError("Pin the index roots")
    return tuple(str(PurePosixPath(root)) for root in roots)


def indexed_files(files, roots):
    """Select the ordinary text files under the index roots, as source_files exports them."""
    return {
        name: text
        for name, text in files.items()
        if ordinary(name)
        and "\0" not in text
        and any(root == "." or name == root or name.startswith(root + "/") for root in roots)
    }


def git(repo, *args, data=None):
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", "-C", str(repo), *args],
        input=data,
        capture_output=True,
        check=True,
        env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    ).stdout


def source_files(repo, commit, roots):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise PermissionError("Pin the public commit")
    roots = index_roots(roots)
    # "." selects the whole tree, so ls-tree then takes no pathspec.
    paths = () if "." in roots else roots
    if git(repo, "rev-parse", commit + "^{commit}").decode().strip() != commit:
        raise PermissionError("Git source commit differs")
    output = {}
    total = 0
    # Roots are plain paths; ls-tree must not read ':' pathspec magic such as ':/'.
    for record in git(repo, "--literal-pathspecs", "ls-tree", "-rz", commit, "--", *paths).split(
        b"\0"
    ):
        if not record:
            continue
        metadata, raw = record.split(b"\t", 1)
        mode, kind, oid = metadata.decode().split()
        path = raw.decode()
        if not ordinary(path):
            continue
        if mode not in {"100644", "100755"} or kind != "blob":
            raise PermissionError("Nonregular indexed source")
        size = int(git(repo, "cat-file", "-s", oid))
        total += size
        if size > 1024 * 1024 or total > 20 * 1024 * 1024:
            raise ValueError("Public source exceeds preparation bounds")
        raw = git(repo, "cat-file", "blob", oid)
        if b"\0" in raw:
            continue
        try:
            output[path] = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue  # Binary fixtures stay in the checkout, outside the text index.
    if not output:
        raise PermissionError("Indexed text tree is empty")
    return output
