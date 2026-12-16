"""The extractor's scope label of a fact: where the user said it applies."""

from __future__ import annotations

from typing import Final

_SCOPED: Final = frozenset({"session", "branch"})


def parse_scope(raw: object) -> str:
    """The label `session` or `branch`, in any case; "" for `everywhere`, a missing label
    and anything else: an unclear label applies everywhere."""
    scope = str(raw or "").strip().lower()
    return scope if scope in _SCOPED else ""
