"""An exclusive, nonblocking lock on a dedicated lock file, released on close."""

from __future__ import annotations

import sys

if sys.platform == "win32":
    import msvcrt

    def lock_exclusive(fd: int) -> None:
        """Lock the first byte, even on an empty file. The descriptor is freshly opened."""
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except PermissionError as e:
            raise BlockingIOError("another process holds the lock") from e

else:
    import fcntl

    def lock_exclusive(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
