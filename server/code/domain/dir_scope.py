"""A directory scope as `code.diagram kind=module` and `code.read` with `prefix` name and
describe it: one prefix normalizer, so a spelling names the same scope in both ops, the
directory its children are named under, and how their summaries count what they hold."""

from __future__ import annotations

import re

# Leading `./` and `/` segments in any order, matched in one linear pass.
_LEADING_DOT_SLASHES = re.compile(r"\A(?:\.?/)*")


def normalize_prefix(prefix: str) -> str | None:
    """`prefix` as the index stores paths: whitespace stripped, backslashes read as `/`,
    leading `./` and `/` stripped, and `.` the root (""); None when it is no
    repository-relative path (a NUL, a `..` segment, or an empty segment other than one
    trailing `/`). It matches raw, as `code.files path_prefix` does: `server/code` covers
    `server/code/**` and `server/code_x/**`."""
    p = _LEADING_DOT_SLASHES.sub("", prefix.strip().replace("\\", "/"))
    if p == ".":
        return ""
    parts = p.removesuffix("/").split("/")
    if p and ("\0" in p or ".." in parts or "" in parts):
        return None
    return p


def base_dir(prefix: str) -> str:
    """The directory a prefix's children are named under: the prefix itself when it ends
    in `/`, else everything up to and including its last `/`, else the root ("")."""
    return prefix if prefix.endswith("/") else prefix[: prefix.rfind("/") + 1]


def counted(n: int, one: str, many: str) -> str:
    """`n` with its noun phrase in the singular when it is 1, else in the plural."""
    return f"{n:,} {one if n == 1 else many}"
