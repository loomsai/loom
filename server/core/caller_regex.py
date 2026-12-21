"""Regexes a caller sends (code.grep, code.search, context.fetch), compiled with RE2.

RE2 matches in time linear in the input, so no pattern can backtrack for
minutes on a crafted line, and it is the engine ClickHouse's `match()` uses,
so a pattern means the same thing in SQL and in Python. Constructs RE2 does
not have (backreferences, lookaround) are refused, not emulated.
"""

from __future__ import annotations

from typing import Any, Final

import re2

from server.core.errors import ValidationError
from server.core.hashing import valid_unicode

# RE2's reason for a pattern whose program passes `max_mem`; it quotes no fragment.
_TOO_LARGE: Final = "pattern too large - compile failed"


class PatternTooLargeError(ValidationError):
    """The refusal of a pattern whose program passes RE2's memory bound (`max_mem`): a
    caller that names its own bound catches it, and the wire sees a ValidationError."""


def compile_caller_regex(
    pattern: str,
    *,
    case_sensitive: bool = True,
    dot_nl: bool = False,
    match_only: bool = False,
    max_mem: int | None = None,
) -> Any:
    """The compiled RE2 pattern, or ValidationError (422) naming what RE2 refused,
    with the fragment RE2 names in `refused` and where it first stands in the
    pattern in `position` (PatternTooLargeError past `max_mem`). A lone surrogate,
    which JSON can carry and RE2's UTF-8 cannot hold, is refused at its `position`
    and never quoted. `dot_nl` lets `.` match a newline, as ClickHouse's `match()`
    compiles; `match_only` keeps no unnamed capture groups (a yes/no search);
    `max_mem` bounds the memory RE2 keeps for the pattern, its DFA cache included."""
    if not valid_unicode(pattern):
        raise ValidationError(
            "pattern holds a lone surrogate (half of a UTF-16 pair, which UTF-8 cannot encode)",
            position=next(i for i, ch in enumerate(pattern) if not valid_unicode(ch)),
        )
    options = re2.Options()
    options.case_sensitive = case_sensitive
    options.dot_nl = dot_nl
    options.never_capture = match_only
    if max_mem is not None:
        options.max_mem = max_mem
    options.log_errors = False
    try:
        return re2.compile(pattern, options)
    except re2.error as e:
        reason = e.args[0] if e.args else ""
        if isinstance(reason, bytes):
            reason = reason.decode("utf-8", "replace")
        # RE2 reads "<what>: <fragment>"; a refusal without a fragment names no place.
        _, named, fragment = reason.partition(": ")
        extra: dict[str, Any] = {"refused": fragment} if named and fragment else {}
        if extra and (position := pattern.find(fragment)) >= 0:
            extra["position"] = position
        error = PatternTooLargeError if reason == _TOO_LARGE else ValidationError
        raise error(
            f"pattern is not a valid RE2 regular expression ({reason}); "
            "escape literal punctuation (for example, \\( matches a literal opening "
            "parenthesis), or correct the regex syntax; "
            "RE2 has no backreferences or lookaround",
            **extra,
        ) from None
