"""Claim conditions: a claim name and the value a token's claim must hold, exactly or as a
prefix when the value ends in `*` (`star_patterns.matches`, which a workload trust's
conditions in `server.auth.machines` use too).

An end-user issuer, an org's own or a platform one, names its conditions as
`required_claims`: `parse` reads them from a request, a stored row or the platform
setting, and `unmet` names the first one a verified token misses.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Final

from server.core import star_patterns

# not a setting: org.issuers.set's description and security.md state the number
MAX_CONDITIONS: Final = 16
# not a setting: the op's input model states the length of each claim name and value
MAX_CHARS: Final = 256
_NAME = re.compile(rf"[!-~]{{1,{MAX_CHARS}}}")  # printable ASCII, no space
# (claim name, expected value) pairs sorted by name; () holds no condition.
Conditions = tuple[tuple[str, str], ...]


def _spelling(value: object) -> str | None:
    """A claim value as its JSON spelling when it is a string, a boolean or an integer."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return None


def claim_meets(value: object, want: str) -> bool:
    """Whether a claim's value meets `want`. A list meets it when one element does. A
    string, boolean or integer is compared by its JSON spelling; any other value never
    meets one."""
    if isinstance(value, list):
        return any(
            (s := _spelling(v)) is not None and star_patterns.matches(want, s) for v in value
        )
    s = _spelling(value)
    return s is not None and star_patterns.matches(want, s)


def unmet(conditions: Conditions, claims: Mapping[str, object]) -> str | None:
    """The name of the first condition, in name order, that `claims` does not meet; a
    missing claim meets none. None when every condition holds."""
    for name, want in conditions:
        if name not in claims or not claim_meets(claims[name], want):
            return name
    return None


def parse(raw: object, *, what: str) -> Conditions:
    """The conditions `raw` maps, sorted by claim name. Raises ValueError naming `what`
    and the claim, never its value: for a value that is not a mapping, more than
    `MAX_CONDITIONS` entries, a name that is not 1 to `MAX_CHARS` printable ASCII
    characters, or a value that is not text of 1 to `MAX_CHARS` characters, holds a
    control character or is a bare `*`, which every value would meet."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"{what}: map each claim name to the value its tokens must carry")
    if len(raw) > MAX_CONDITIONS:
        raise ValueError(f"{what}: at most {MAX_CONDITIONS} claim conditions")
    for name, want in raw.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError(
                f"{what}: a claim name is 1 to {MAX_CHARS} printable ASCII characters, no space"
            )
        if not isinstance(want, str) or not 0 < len(want) <= MAX_CHARS:
            raise ValueError(f"{what}: claim {name!r} takes text of 1 to {MAX_CHARS} characters")
        if any(unicodedata.category(c) == "Cc" for c in want):
            raise ValueError(f"{what}: the value of claim {name!r} holds a control character")
        if want == "*":
            raise ValueError(
                f"{what}: claim {name!r} takes a value or a prefix before `*`; a bare `*` "
                "would accept any value"
            )
    return tuple(sorted(raw.items()))
