"""The grammar of a vocabulary entry's code ref: `[<repo>:]<path>[#<symbol>]`.

A ref is split on its first `#` (a repository reference never holds one), then its head
on its last `:`, so a repository written as a remote with a `:` of its own
(`git@host:owner/name.git:src/x.py#X`) parses. The repository part takes every form
`--repo` takes; omitted, the namespace's one repository is meant. A ref is stored in id
form, `<repo_id>:<path>[#<symbol>]`, which survives a repository rename and is itself a
valid ref text, and shown in display form, `<owner/name>:<path>[#<symbol>]`.

Pure: no I/O.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from hashlib import sha256
from typing import Final

# not a setting: the wire bound of one ref's text
REF_TEXT_MAX: Final = 1_200


@dataclass(frozen=True, slots=True)
class ParsedRef:
    repo: str  # as written; '' when omitted
    path: str  # repo-relative, normalised: no leading './' or '/'
    symbol: str  # qualified or bare name; '' for a file ref


class RefSyntax(ValueError):
    """A ref that does not parse. `reason` is one of: empty, no_path, colon_in_path,
    hash_in_symbol, path_escape."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def parse_ref(text: str) -> ParsedRef:
    """`text` as repository, path and symbol; RefSyntax when it does not parse. A symbol
    may hold `:` (C++ `ns::X`) but not `#`. A repository part holds a `:` only in a form
    that names a host first (`login@host:path`, `host:port/path`), after a scheme, or as
    `repo:<id>`; a host holds no `/`, so a `:` after the first `/` past the scheme was
    meant for the path, which cannot hold one. With no repository written, a path's `:`
    reads as the separator: `src/a:b.py` names repository `src/a`, which is also an
    `owner/name`."""
    text = text.strip()
    if not text:
        raise RefSyntax("empty")
    head, _, symbol = text.partition("#")
    if "#" in symbol:
        raise RefSyntax("hash_in_symbol")
    repo, _, path = head.rpartition(":")
    if ":" in repo.split("://", 1)[-1].partition("/")[2]:
        raise RefSyntax("colon_in_path")
    if not path:
        raise RefSyntax("no_path")
    if path.startswith("/"):
        raise RefSyntax("path_escape")
    path = posixpath.normpath(path)
    if path == ".." or path.startswith("../"):
        raise RefSyntax("path_escape")
    if path == ".":
        raise RefSyntax("no_path")
    return ParsedRef(repo, path, symbol)


def _ref(repo: str, path: str, symbol: str) -> str:
    return f"{repo}:{path}#{symbol}" if symbol else f"{repo}:{path}"


def stored_ref(repo_id: str, path: str, symbol: str) -> str:
    """The id form a ref is stored in: `<repo_id>:<path>[#<symbol>]`."""
    return _ref(repo_id, path, symbol)


def split_stored(stored: str) -> tuple[str, str, str]:
    """(repo id, path, symbol) of a stored ref, the inverse of `stored_ref`: the id is 10
    hex and holds no `:`."""
    head, _, symbol = stored.partition("#")
    repo_id, _, path = head.partition(":")
    return repo_id, path, symbol


def shown_ref(repo_name: str, path: str, symbol: str) -> str:
    """The display form a reader sees: `<owner/name>:<path>[#<symbol>]`."""
    return _ref(repo_name, path, symbol)


def ref_key(stored: str) -> str:
    """A stored ref as 16 hex characters (its sha256): the same text gives the same key
    in every build, so a row keyed on it is found again."""
    return sha256(stored.encode()).hexdigest()[:16]
