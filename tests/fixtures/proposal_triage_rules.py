"""What backs each advice reason of a `memory.proposals` answer: for every reason code, the
fields of the same answer a reader can check it against. A reason no served field supports
cannot be checked by the person or the script that reads it, and one computed from
evidence the caller may not read would say that the evidence exists.

The rules read wire fields only. They state what a reader of the answer can check,
whatever way the server computes the advice: `tests/unit/test_proposal_triage_fixture.py`
holds them to the server's set of codes, and
`tests/integration/test_proposal_triage_set.py` to the answers of a running server."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from server.memory.domain.proposal_advice import STALE_AFTER_DAYS

# (the listed proposal, the whole answer, the time of the read as naive UTC) -> backed
Rule = Callable[[Mapping[str, Any], Mapping[str, Any], datetime], bool]


def _graded(proposal: Mapping[str, Any]) -> int:
    return int(proposal["graded_passes"]) + int(proposal["graded_fails"])


def _policy_ready(proposal: Mapping[str, Any], answer: Mapping[str, Any], _: datetime) -> bool:
    policy = answer["policy"]
    return (
        proposal["ready"] == "accept"
        and proposal["graded_passes"] >= policy["min_passes"]
        and proposal["graded_fails"] <= policy["max_fails"]
    )


def _policy_reject(proposal: Mapping[str, Any], answer: Mapping[str, Any], _: datetime) -> bool:
    limit = answer["policy"]["reject_after_fails"]
    return proposal["ready"] == "reject" and limit > 0 and proposal["graded_fails"] >= limit


def _usage_unread(_: Mapping[str, Any], answer: Mapping[str, Any], __: datetime) -> bool:
    return any("usage_unread" in str(note) for note in answer.get("degraded") or [])


def _checks_required(proposal: Mapping[str, Any], _: Mapping[str, Any], __: datetime) -> bool:
    checks = proposal.get("checks")
    return bool(checks) and checks["required"] is True and checks["state"] != "satisfied"


def _stale(proposal: Mapping[str, Any], _: Mapping[str, Any], now: datetime) -> bool:
    created = datetime.fromisoformat(str(proposal["created_at"]))
    if created.tzinfo is not None:
        created = created.astimezone(UTC).replace(tzinfo=None)
    waited = now - created >= timedelta(days=STALE_AFTER_DAYS)
    return waited and proposal["used_count"] == 0


def _source_unavailable(proposal: Mapping[str, Any], _: Mapping[str, Any], __: datetime) -> bool:
    source = proposal.get("source")
    return bool(source) and source["state"] == "unavailable"


RULES: dict[str, Rule] = {
    "policy_ready": _policy_ready,
    "policy_reject": _policy_reject,
    "contradicts_fact": lambda proposal, _, __: proposal["flagged_total"] > 0,
    "harm_reported": lambda proposal, _, __: proposal["harm_count"] > 0,
    "usage_unread": _usage_unread,
    "sensitive": lambda proposal, _, __: proposal["sensitivity"] == "high",
    "checks_required": _checks_required,
    "policy_unmet": lambda proposal, _, __: _graded(proposal) > 0 and proposal["ready"] == "",
    "untested": lambda proposal, _, __: _graded(proposal) == 0,
    "stale": _stale,
    "proposal_changed": lambda proposal, _, __: int(proposal.get("graded_set_aside") or 0) > 0,
    "source_unavailable": _source_unavailable,
    "same_text_pending": lambda proposal, _, __: int(proposal.get("same_text_total") or 0) > 0,
}


def unbacked(proposal: Mapping[str, Any], answer: Mapping[str, Any], now: datetime) -> list[str]:
    """The codes of the proposal's `advice_reasons` that no field of `answer` backs, a
    code with no rule among them."""
    codes = [str(reason["code"]) for reason in proposal["advice_reasons"]]
    return [code for code in codes if code not in RULES or not RULES[code](proposal, answer, now)]
