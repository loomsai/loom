"""A server address as a text shows it.

A message, a repr, a printed line and a printed command that name a server show its
address through `server_shown`: without any `user:password@`, query or fragment, where
a credential can ride. `sendable` is the check a transport, a bot login and a sign-in
client make of their server's address: an `http` or `https` URL with a host that holds
no `@`, and no `%40` in its host part; `not_sendable` words its refusal.
`op_path` is the check a call by name makes of its op name. The refusal of a value
that is no op name repeats it only as `op_name_shown` shows it, and the refusal of a
route that is no path on the server only as `path_shown` does.

The module imports no other module of the package, so the transport, the sign-in and
the command line read the one rule.
"""

from __future__ import annotations

import re

import httpx

# What a text holds in place of a server address that cannot be shown. No client takes
# it as an address, so a printed command that holds it sends no request until the reader
# writes the server's address, without `user:password@`, in its place.
SERVER_PLACEHOLDER = "<server-url>"

# Where a credential can ride in a server address: before an `@`, in a query, in a
# fragment.
_CREDENTIAL_MARKS = "@?#"
# An `@` as its escape. The standard library decodes the host of an address before it
# connects, so in the host part the escape counts as an `@`.
_ESCAPED_AT = "%40"

# An op name: two or more parts joined by `.`, each an ASCII letter followed by ASCII
# letters, digits and `_`. The quantifiers are possessive, so the test keeps nothing of
# a part it has read, whatever the number of parts.
_OP_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*+(?:\.[A-Za-z][A-Za-z0-9_]*+)++")

# The longest op name, or route that is no path, its refusal repeats: a line of a log
# holds it whole.
_MAX_OP_NAME_SHOWN = 64

# A value a refusal repeats: 1 to `_MAX_OP_NAME_SHOWN` characters of printable ASCII.
_OP_NAME_SHOWN = re.compile(rf"[\x20-\x7e]{{1,{_MAX_OP_NAME_SHOWN}}}")


def parses(url: str) -> bool:
    """Whether `url` parses as an http(s) URL with a host."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.host)


def _at_in_host_part(url: str) -> bool:
    """Whether `url` holds `%40` between its `//` and the first `/`, `?` or `#` after
    it, where an address holds its `user:password@`, host and port."""
    return _ESCAPED_AT in re.split("[/?#]", url.partition("//")[2], maxsplit=1)[0]


def sendable(url: str) -> bool:
    """Whether a request goes to `url`: it parses as an http(s) URL with a host and
    holds no `@` anywhere, and no `%40` in its host part. Both are looked for in the
    text, so the answer is the same whatever a sender's library reads as the
    `user:password@` of an address. A `%40` after the host part is an `@` of a path as
    the refusal says to write it."""
    return "@" not in url and not _at_in_host_part(url) and parses(url)


def not_sendable(subject: str, url: str) -> str:
    """What refuses `url`, a value `sendable` does not take, as the address `subject`
    names: an http(s) URL with a host is refused for its `@`, or for the `%40` of its
    host part. The text holds no part of the value."""
    if not parses(url):
        return f"{subject} must be an http(s) URL with a host"
    escaped = "; an @ in its path is written %40" if server_shown(url) == SERVER_PLACEHOLDER else ""
    return f"{subject} must be an http(s) URL without user:password@{escaped}"


def server_shown(server: str) -> str:
    """A server address as a text names it, and as a printed command repeats it after
    `--server`: without `user:password@`, query or fragment. Its path is repeated as
    given: a deployment under a prefix needs it. An address that holds none of `@`, `?`
    and `#`, and no `%40` in its host part, is repeated as given.

    `SERVER_PLACEHOLDER` for an address that still holds `@` once its
    `user:password@` is cut, where what stands before the `@` cannot be told from a
    path, for a value whose host part holds `%40`, and for a value that is no `http`
    or `https` address with a host and holds `@`, `?` or `#`."""
    escaped = _at_in_host_part(server)
    if not escaped and not any(mark in server for mark in _CREDENTIAL_MARKS):
        return server
    if escaped or not parses(server):
        return SERVER_PLACEHOLDER
    shown = str(httpx.URL(server).copy_with(userinfo=b"")) if "@" in server else server
    if "@" in shown:
        return SERVER_PLACEHOLDER
    return re.split("[?#]", shown, maxsplit=1)[0]


def op_name_shown(op: object) -> str:
    """What a refusal names for `op`: the value when it is a text of 1 to
    `_MAX_OP_NAME_SHOWN` characters of printable ASCII, else fixed words. The text is cut
    from the characters that were tested, so it is those whatever a `str` subclass says
    of itself."""
    shown = _OP_NAME_SHOWN.fullmatch(op) if isinstance(op, str) else None
    return shown.group() if shown else "the op name given"


def path_shown(path: object) -> str:
    """What a refusal names for a route that is no path on the server: the value, quoted,
    when it is a text of 1 to `_MAX_OP_NAME_SHOWN` characters of printable ASCII that
    holds none of `@`, `?` and `#`, where a credential can ride in an address; else fixed
    words. The text is cut from the characters that were tested, as `op_name_shown`
    cuts its own."""
    shown = _OP_NAME_SHOWN.fullmatch(path) if isinstance(path, str) else None
    if shown is None or any(mark in shown.group() for mark in _CREDENTIAL_MARKS):
        return "the path given"
    return repr(shown.group())


def op_path(op: object) -> str:
    """The path a call by name posts `op` to. Raises ValueError for a value that is no
    op name; its text names the value as `op_name_shown` does. The path is cut from the
    characters that were tested, so it is those whatever a `str` subclass formats as."""
    name = _OP_NAME.fullmatch(op) if isinstance(op, str) else None
    if name:
        return "/v1/" + name.group()
    raise ValueError(f"{op_name_shown(op)}: not an op name a request can carry")
