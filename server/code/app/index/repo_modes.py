"""Modes for what Loom writes under the code repos root (`var/code_repos`).

The host operator and the containers (uid 999) can share that directory through a
group the operator names (`code_repos_shared_gid`): a mirror or checkout directory that
belongs to that group is 2770, so either side can fetch into and check out what the
other made, and a lock file is 0660 when the directory that holds it belongs to the
group and new files inherit it. Any other directory stays the owner's alone
(0700). Inside them git's files give
the group what they give the owner (its objects stay read-only). Every other user is
shut out, so a restricted entry stays unreadable to them."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from server.settings import settings

# What the server's user and its group may do; others get nothing.
REPO_UMASK = 0o007
# A mirror or checkout directory in the shared group, and outside it.
SHARED_DIR_MODE = 0o2770
PRIVATE_DIR_MODE = 0o700
# A lock file beside a mirror in the shared group, and outside it.
SHARED_LOCK_MODE = 0o660
PRIVATE_LOCK_MODE = 0o600


@contextmanager
def repo_umask() -> Iterator[None]:
    """The process umask is `REPO_UMASK` inside the block and the previous one after
    it, when `code_repos_shared_gid` names a group to share with; unset, the block
    keeps the caller's umask. Files that must stay the owner's alone set their mode
    explicitly."""
    if settings.code_repos_shared_gid is None:
        yield
        return
    previous = os.umask(REPO_UMASK)
    try:
        yield
    finally:
        os.umask(previous)


def _shared(gid: int) -> bool:
    """Whether `gid` is the group the operator shares the root with (never when unset)."""
    return gid == settings.code_repos_shared_gid


def repo_dir_mode(gid: int) -> int:
    """The mode of a mirror or checkout directory whose group is `gid`: `SHARED_DIR_MODE`
    when that is `code_repos_shared_gid` (the group those bits open it to), with the
    setgid bit so new entries keep that group even where an exact chmod once cleared
    it, and `PRIVATE_DIR_MODE` otherwise."""
    return SHARED_DIR_MODE if _shared(gid) else PRIVATE_DIR_MODE


def lock_file_mode(path: str) -> int:
    """Grant group access only when the new file will belong to the shared group."""
    if os.name == "nt":
        return PRIVATE_LOCK_MODE
    parent = os.stat(os.path.dirname(os.path.abspath(path)))
    inherits_group = bool(parent.st_mode & stat.S_ISGID) or parent.st_gid == os.getegid()
    return SHARED_LOCK_MODE if _shared(parent.st_gid) and inherits_group else PRIVATE_LOCK_MODE


def prepare_lock_file(path: str) -> int:
    """Create the containing directory and choose the new lock file's mode."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    return lock_file_mode(path)


def set_repo_dir_mode(path: str) -> int:
    """Set and return the mode of the directory whose group we checked.

    A checkout can move between the group lookup and the mode change. Keep the
    descriptor for both, and drop trailing slashes so O_NOFOLLOW sees the final name.
    """
    directory = Path(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(directory, flags)
    except PermissionError:
        # A directory without owner read permission must still lose outside access.
        from server.code.app.index.tier_caches import _chmod_dir

        _chmod_dir(directory, PRIVATE_DIR_MODE)
        fd = os.open(directory, flags)
    try:
        want = repo_dir_mode(os.fstat(fd).st_gid)
        os.fchmod(fd, want)
        return want
    finally:
        os.close(fd)
