"""How a decision's answer reached Loom and whom it was for: the record fields
`answered_via`, `addressed_to` and `question_id`, which the server sets, never a body."""

from __future__ import annotations

from dataclasses import dataclass

# How an answer reached Loom; '' when it is not known. Readers map any other stored value
# to '' (`known_answered_via`).
ANSWERED_VIA: tuple[str, ...] = ("dashboard", "cli", "in_session", "mcp", "agent_http", "http")
# The values that mean a person answered: only these settle later questions by default.
PERSON_ANSWERED: frozenset[str] = frozenset({"dashboard", "cli", "in_session"})


@dataclass(frozen=True, slots=True)
class DecisionProvenance:
    """What a decision write stores of its answer: how it came, the person it was for
    (the folded `label_actor` of a `human:` principal, '' for anyone), the question it
    answers, and the decision maker the server proved ('' keeps the body's rule)."""

    answered_via: str = ""
    addressed_to: str = ""
    question_id: str = ""
    decision_maker: str = ""


def known_answered_via(value: object) -> str:
    """A stored `answered_via` as this build reads it: a value it does not know reads ''."""
    text = str(value or "")
    return text if text in ANSWERED_VIA else ""
