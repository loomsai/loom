"""A spec's link pattern: a link template with exactly one `{id}` that maps an upstream
link to the id of the document it names, the inverse of the fetch's `link_template`.

Resolving a link is one prefix test and one suffix test, so a pattern costs no
backtracking whatever link it is given. The server holds the same rules for the links a
person pastes; both copies are held to `source_worker/tests/fixtures/link_pattern_cases.json`.
"""

from __future__ import annotations

from typing import Final, Literal

LINK_PATTERN_MAX: Final = 512  # not a setting: the spec's bound on a link pattern
_ID: Final = "{id}"
_SCHEMES: Final = ("http", "https")

Rule = Literal["size", "scheme", "id", "host", "brace", "fragment"]


def _authority_end(rest: str) -> int:
    """Where the authority of `rest`, a link after its `://`, ends: at its first '/',
    '?', '#' or '{', else at its end."""
    ends = [at for at in map(rest.find, "/?#{") if at >= 0]
    return min(ends, default=len(rest))


def _inside_authority(rest: str) -> bool:
    """Whether the one `{id}` of `rest`, a pattern after its `://`, falls inside the
    authority. It may follow a whole host, with its port, when a path, a query, a
    fragment or nothing comes after it; anywhere else in the authority it is part of
    a name, as in `https://docs.{id}.example/` and `https://docs.example:{id}/`."""
    end = _authority_end(rest)
    if rest.find(_ID) != end:
        return False
    host, after = rest[:end], rest[end + len(_ID) :]
    return not host or host.endswith((".", "-", ":")) or after[:1] not in ("", "/", "?", "#")


def check(pattern: str) -> Rule | None:
    """The first rule `pattern` breaks, checked in this order, or None:
    - `size`: over LINK_PATTERN_MAX characters;
    - `scheme`: no `http://` or `https://` (a `{id}` inside the scheme breaks it too);
    - `id`: not exactly one `{id}`, or `{id}` inside the authority, as
      `https://{id}.example/`, `https://docs.{id}.example/` and `https://{id}`;
    - `host`: no host, or a user name;
    - `brace`: another `{` or `}`;
    - `fragment`: a `#`.
    `{id}` may follow the host directly (`https://site.example{id}`): the id is then the
    link's path and query."""
    if len(pattern) > LINK_PATTERN_MAX:
        return "size"
    scheme, separator, rest = pattern.partition("://")
    if not separator or scheme.lower() not in _SCHEMES:
        return "scheme"
    if pattern.count(_ID) != 1 or _inside_authority(rest):
        return "id"
    authority = rest[: _authority_end(rest)]
    if not authority or "@" in authority:
        return "host"
    others = pattern.replace(_ID, "")
    if "{" in others or "}" in others:
        return "brace"
    if "#" in pattern:
        return "fragment"
    return None


def _split(link: str) -> tuple[str, str] | None:
    """`link` as its origin, `scheme://authority` in lower case, and the rest."""
    scheme, separator, rest = link.partition("://")
    if not separator:
        return None
    end = _authority_end(rest)
    return f"{scheme}://{rest[:end]}".lower(), rest[end:]


def link_id(pattern: str, link: str) -> str | None:
    """The upstream id `link` names under `pattern`, a pattern `check` admits, or None.
    The link's fragment is dropped. Scheme and host compare in any case, the rest
    exactly, and percent escapes stay as written. The id is the non-empty text between
    what the pattern holds before `{id}` and what it holds after, and may hold any
    character but '#'. In the host form the id is the link's path and query and starts
    with '/', so a longer host never matches; otherwise a pattern without '?' drops the
    link's query, so a link pasted with a tracking query names the stored id."""
    before, _, after = pattern.partition(_ID)
    want, split = _split(before), _split(link.partition("#")[0])
    if want is None or split is None or want[0] != split[0]:
        return None
    prefix, rest = want[1], split[1]
    if not prefix:
        if not rest.startswith("/"):
            return None
    elif "?" not in pattern:
        rest = rest.partition("?")[0]
    if len(rest) <= len(prefix) + len(after):
        return None
    if not rest.startswith(prefix) or not rest.endswith(after):
        return None
    return rest[len(prefix) : len(rest) - len(after)]
