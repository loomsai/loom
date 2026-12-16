"""The definitions of one name in a memory.ask window.

A definition a search served carries the other live definitions of its names
(`use_guidance.definition_dispute`). The answering model reads each one the hit lists, by
its key alone when the ask holds such a row out of its pool, is told when the list is cut,
is told to prefer none, and is told that a later date replaces nothing: a second
definition of a name is another team's or an open disagreement, never a correction of the
first. The policy is fixed. Pure; no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from server.memory.domain.definition_disputes import (
    ALLOWED,
    ALTERNATIVES,
    PERIOD_KEYS,
    SCOPE_KEYS,
)
from server.memory.domain.definitions import DEFINITION_KEY_PREFIX
from server.memory.domain.memory_types import DEFINITION
from server.memory.domain.prompt_fence import fence, fence_label
from server.memory.domain.use_guidance import DefinitionDisputeDetail, OtherClaim

# What stands for the text of a claim whose body the response does not carry.
_NO_TEXT = "(text not shown)"
# Printed under a definition whose dispute object is incomplete: it lists the first
# `OTHER_CLAIMS` other definitions, each cut at `OTHER_BODY_CHARS`.
CUT_LINE = (
    "[undated] (definition; other definitions of this name, or part of their text, are not shown)"
)


def is_definition(m: Any) -> bool:
    """Whether a window row is a definition under a `definition/` key."""
    return str(getattr(m, "memory_type", "") or "") == DEFINITION and str(
        getattr(m, "memory_key", "") or ""
    ).startswith(DEFINITION_KEY_PREFIX)


def _detail(m: Any) -> DefinitionDisputeDetail | None:
    guidance = getattr(m, "use_guidance", None)
    detail = getattr(guidance, "definition_dispute", None)
    return detail if isinstance(detail, DefinitionDisputeDetail) else None


def other_claims(m: Any) -> list[OtherClaim]:
    """The other definitions of its names a definition row carries, as the ask reads
    them: one the ask holds out of its pool (`_ask_withheld_claims`) without its text.
    None for any other row."""
    detail = _detail(m) if is_definition(m) else None
    if detail is None:
        return []
    withheld = getattr(m, "_ask_withheld_claims", None) or ()
    return [
        other.model_copy(update={"body": None}) if other.memory_key in withheld else other
        for other in detail.others
    ]


def claims_cut(m: Any) -> bool:
    """Whether a definition row's other claims are not all of them, or not whole."""
    detail = _detail(m) if is_definition(m) else None
    return detail is not None and detail.incomplete


def holds_definitions_of_one_name(window: list[Any]) -> bool:
    """Whether a window may hold more than one definition of a name: one of its
    definitions lists other claims, or was not proven alone (its dispute reads anything
    but `none`, or it has no guidance). A definition proven alone in its names is not
    one."""
    for m in window:
        if not is_definition(m):
            continue
        guidance = getattr(m, "use_guidance", None)
        if guidance is None or getattr(guidance, "dispute", "unknown") != "none":
            return True
        if other_claims(m):
            return True
    return False


def _scope(applies_to: dict[str, str]) -> str:
    """What tells a definition from another: its team, product and period, not its note."""
    told_by = (*SCOPE_KEYS, *PERIOD_KEYS)
    declared = [f"{k}={fence_label(applies_to[k])}" for k in told_by if k in applies_to]
    return ", ".join(declared) or "no declared scope"


def _mark(detail: DefinitionDisputeDetail, key: str, other: OtherClaim) -> str:
    """How `other` stands to the definition `key` whose dispute object lists it."""
    key = fence_label(key)
    if detail.state == ALTERNATIVES:
        return (
            f"ALTERNATIVE to {key}, applies to {_scope(other.applies_to)}; "
            f"{key} applies to {_scope(detail.applies_to)}"
        )
    if detail.state == ALLOWED:
        return f"BOTH APPLY with {key}"
    return f"DISPUTED with {key}"


@dataclass(frozen=True)
class WindowClaims:
    """How a window prints the other claims of its definitions."""

    # By a row's position: the mark its type parenthesis carries. Set on a row that is
    # another claim of a definition of the window, which is printed once, as that row.
    row_marks: dict[int, str] = field(default_factory=dict)
    # By a definition's position: the claims printed under it, each with its mark.
    printed: dict[int, list[tuple[OtherClaim, str]]] = field(default_factory=dict)
    # The positions of the definitions whose other claims are cut (`claims_cut`).
    cut: set[int] = field(default_factory=set)

    def bodies(self) -> list[str]:
        """Each printed claim's key and text: parts of the request's fence nonce."""
        return [
            f"{other.memory_key}\x00{other.body or ''}"
            for claims in self.printed.values()
            for other, _ in claims
        ]

    def lines(self, at: int, nonce: str) -> list[str]:
        """The lines printed under the definition at `at`, each claim's text fenced
        under its own key, and last the line that says the claims are cut."""
        lines = [
            f"[undated] [{other.memory_key}] (definition; {mark}) "
            f"{_NO_TEXT if other.body is None else fence(other.memory_key, other.body, nonce)}"
            for other, mark in self.printed.get(at, ())
        ]
        return [*lines, CUT_LINE] if at in self.cut else lines


def window_claims(window: list[Any]) -> WindowClaims:
    """The other claims of the window's definitions: a claim that is a row of the
    window marks that row, and every other one is printed under its definition."""
    rows: dict[str, int] = {}
    for i, m in enumerate(window):
        if is_definition(m):
            rows.setdefault(str(m.memory_key), i)
    claims = WindowClaims()
    for i in rows.values():
        detail = _detail(window[i])
        if detail is None:
            continue
        for other in other_claims(window[i]):
            mark = _mark(detail, str(window[i].memory_key), other)
            if other.memory_key in rows:
                claims.row_marks.setdefault(rows[other.memory_key], mark)
            else:
                claims.printed.setdefault(i, []).append((other, mark))
        if detail.incomplete:
            claims.cut.add(i)
    return claims


def claim_chars(other: OtherClaim) -> int:
    """The characters of the key and text in the line a window prints for `other`."""
    return len(other.memory_key) + len(other.body or _NO_TEXT)


def evidence_rows(window: list[Any], cited: list[str]) -> list[Any]:
    """The rows an answer's citations rest on: the window rows it cites and, after each
    cited definition, the other claims of its names, each once: the window row of a
    claim that is one, else a row of the claim's key and text. A claim that is no
    window row and is cited by its own key is one too."""
    want = set(cited)
    rows: dict[str, Any] = {}
    for m in window:
        rows.setdefault(str(getattr(m, "memory_key", "") or ""), m)
    out: list[Any] = []
    handed: set[int] = set()  # the window rows in `out`, by identity
    printed: set[str] = set()  # the claims in `out` that are no window row, by key

    def hand(row: Any) -> None:
        if id(row) not in handed:
            handed.add(id(row))
            out.append(row)

    for m in window:
        key = str(getattr(m, "memory_key", "") or "")
        if key in want:
            hand(m)
        for other in other_claims(m):
            if other.memory_key in rows:
                if key in want:
                    hand(rows[other.memory_key])
            elif (
                other.body is not None
                and other.memory_key not in printed
                and (key in want or other.memory_key in want)
            ):
                printed.add(other.memory_key)
                out.append(SimpleNamespace(memory_key=other.memory_key, content_excerpt=other.body))
    return out
