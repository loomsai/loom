"""Write a file so that a reader sees its old bytes or its new ones, never a part."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def write_atomic(path: Path, data: bytes, mode: int | None = None) -> None:
    """Write through a temporary file in the same folder, renamed over `path`. The file
    gets `mode`; by default it keeps its mode, and a new one gets the umask's. The
    temporary name is random and created only where nothing is, so a link a repository
    holds under it is refused, never followed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    # `O_BINARY` is where an open is otherwise in text mode, which would rewrite line ends.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    # 0o666 under the umask, the mode of a file created as usual. Outside the `try`: a
    # name this run did not create is not its to remove.
    fd = os.open(tmp, flags, 0o666)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mode is None and path.exists():
            mode = path.stat().st_mode & 0o7777
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
