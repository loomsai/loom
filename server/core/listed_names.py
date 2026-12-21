"""The names an answer may repeat.

An answer lists a name a caller chose whole or not at all: a name that is empty, is not
valid UTF-8 or is past the bound on listed names is written `NAME_NOT_SHOWN`, never cut
(`shown_name`, `quoted_name`). In a sentence the name stands between single quotes, with
each quote mark, backslash, control character, separator and character that renders as
nothing written as an escape. A refusal names the org and namespace a request sent as one
such name (`quoted_scope`), and lists several names together or not at all
(`quoted_names`). The transports bound the argument names an answer lists with the same
rule (`names_fit`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

from server.core.invisible_chars import backslash_escape_invisible

# The bytes of names an answer lists. A response head then fits one 4,096-byte page for an
# answer that lists 2,046 bytes of unread names after 900 of the op's own unapplied fields:
# measured with the headers the app and the ASGI server set on every answer, the
# `Content-Encoding` and `Vary` of a compressed answer, and the transport's own at their
# largest (`tests/unit/test_argument_names_listed.py`).
_LISTED_NAME_BYTES = 2048


def bounded_json_string_size(value: str, budget: int) -> int | None:
    """The value's escaped JSON size, or None if it cannot be echoed."""
    if len(value) > budget:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    size = len(json.dumps(value, ensure_ascii=True))
    return size if size <= budget else None


# The ", " between echoed names, counted for each name.
_NAME_SEPARATOR_BYTES = 2


def names_fit(names: Iterable[str]) -> bool:
    """Whether `names` can be listed: none is empty, each encodes as UTF-8, and together
    they stay within `_LISTED_NAME_BYTES`, a name counted as the longer of its escaped JSON
    form and its percent-encoded header form. An empty name has no header form: a header
    of it alone is no header. It reads no name after the first that does not fit."""
    budget = _LISTED_NAME_BYTES
    for name in names:
        size = bounded_json_string_size(name, budget - _NAME_SEPARATOR_BYTES) if name else None
        if size is None:
            return False
        size = max(size, len(quote(name, safe="")))
        if size > budget - _NAME_SEPARATOR_BYTES:
            return False
        budget -= size + _NAME_SEPARATOR_BYTES
    return True


# What an answer says where a name the caller chose cannot be listed.
NAME_NOT_SHOWN = "(name not shown)"


def shown_name(name: Any) -> str | None:
    """`name` when an answer may repeat it: a string that can be listed (`names_fit`),
    whole. None for any other value: a name is never cut."""
    return name if isinstance(name, str) and names_fit((name,)) else None


_QUOTE_MARK = re.compile("(['\"])")


def _escaped(name: str) -> str:
    """`name` as it stands between the quotes of a quoted name: what `repr` escapes (a
    backslash, a control character, a separator, a character that does not print), each
    character that renders as nothing, and each quote mark as its hexadecimal escape.
    `repr` doubles a backslash of the name first, so no two names share one text."""
    # The pieces between the quote marks hold none, so `repr` writes each between single
    # quotes with no quote mark escaped; the marks are the odd pieces.
    return "".join(
        f"\\x{ord(piece):02x}" if at % 2 else backslash_escape_invisible(repr(piece)[1:-1])
        for at, piece in enumerate(_QUOTE_MARK.split(name))
    )


def quoted_name(name: Any) -> str:
    """The name as an answer's sentence holds it: whole between single quotes and escaped
    (`_escaped`), so the text between the quotes holds no quote mark and nothing a reader
    cannot see. `NAME_NOT_SHOWN` when the name cannot be listed, or when its quoted form
    is past the bound on a listed name: the escape of a quote mark, a backspace or a form
    feed is longer than `names_fit` counts the character."""
    shown = shown_name(name)
    if shown is None:
        return NAME_NOT_SHOWN
    quoted = f"'{_escaped(shown)}'"
    fits = len(quoted.encode()) <= _LISTED_NAME_BYTES - _NAME_SEPARATOR_BYTES
    return quoted if fits else NAME_NOT_SHOWN


def quoted_names(names: Iterable[Any]) -> str | None:
    """`names` as an answer's sentence lists them together: each as `quoted_name` writes
    it, with `, ` between them. None when one of them is written `NAME_NOT_SHOWN`, when
    they cannot be listed together (`names_fit`) or when the list as written is past the
    bound `quoted_name` holds one name to: names are listed together or not at all, and
    an answer that cannot list them counts them."""
    named = list(names)
    quoted = [quoted_name(name) for name in named]
    if NAME_NOT_SHOWN in quoted or not names_fit(named):
        return None
    listed = ", ".join(quoted)
    fits = len(listed.encode()) <= _LISTED_NAME_BYTES - _NAME_SEPARATOR_BYTES
    return listed if fits else None


def quoted_scope(org: str, namespace: str | None) -> str:
    """`<org>/<namespace>` as a refusal names it: the pair as one name, quoted and
    escaped, or `NAME_NOT_SHOWN` when it cannot be listed (`quoted_name`). The pair is
    written as one name, so a part that holds the separator is not told apart."""
    return quoted_name(f"{org}/{namespace}")
