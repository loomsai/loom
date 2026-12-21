"""A namespace's stored finding counts as one caller reads them: which worklist kinds
the caller's role is shown, and the codes the answered days hold.

A stored key is '<source>.<code>': the text before the first dot is the source, the rest
the code. Two sources can hold one code name, so a code is identified by its whole key.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from server.memory.domain import worklist
from server.memory.domain.finding_counts import SOURCES

_WORKLIST = SOURCES[2]


@dataclass(frozen=True)
class Code:
    """One stored code, as the newest answered day that counted it stored it."""

    key: str
    source: str
    code: str
    # '' for a key the day stored no severity for: a worklist kind has none.
    severity: str
    # 0 for a key the day stored no version for.
    rule_version: int


def shown_worklist(caller: worklist.Caller) -> list[str] | None:
    """The worklist keys the caller is shown: those of the kinds its role may list, but
    for a kind that counts a caller below admin less than an admin
    (`worklist.NARROWED_BELOW_ADMIN`), whose stored count is an admin's. None for an
    admin, who is shown every stored key. A stored kind this build's table does not hold
    is in no list, so it is withheld below admin: a role that cannot be compared
    withholds the count."""
    if caller.role == worklist.LISTING_ROLES[-1]:
        return None
    return [
        f"{_WORKLIST}.{k.kind}"
        for k in worklist.KINDS
        if worklist.may_list(k, caller) and k.kind not in worklist.NARROWED_BELOW_ADMIN
    ]


def _order(code: Code) -> tuple[int, str, str]:
    """The sources in the order they are stored, any other after them, then the code."""
    known = code.source in SOURCES
    return (SOURCES.index(code.source) if known else len(SOURCES), code.source, code.code)


def codes(days: Sequence[Mapping[str, Any]]) -> list[Code]:
    """Every key the answered `days` counted, zero included, once, by source and code.
    `days` are the stored days newest first (`store.finding_counts.stored_days`), so a
    code's severity and rule version are those of the newest day that counted it."""
    found: dict[str, Code] = {}
    for day in days:
        for key in day["ran"]:
            if key in found:
                continue
            source, _, code = key.partition(".")
            found[key] = Code(
                key=key,
                source=source,
                code=code,
                severity=str(day["severity"].get(key, "")),
                rule_version=int(day["rule_versions"].get(key, 0)),
            )
    return sorted(found.values(), key=_order)
