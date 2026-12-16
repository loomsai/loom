"""Git's object id for file content, computed without git. Pure."""

from __future__ import annotations

import hashlib


def blob_sha(data: bytes) -> str:
    """git's identity for file content: sha1("blob <len>\\0" + bytes). What `git
    ls-tree` prints per path and what `git hash-object` computes — so a row that records
    it can be compared with a tree listing without reading a single blob."""
    h = hashlib.sha1(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()
