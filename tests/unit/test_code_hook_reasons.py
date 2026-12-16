"""The closed sets a code hook writes to `code.hook_events`
(`server/code/domain/hook_events.py`): the reasons a call ran locally are the code
hook's pass reasons with the new ones, the decision and follow-up tuples are the
table's Enum8 values in order, and the agent-use page lists every event field and reason.
CH-free."""

from __future__ import annotations

import re
from pathlib import Path

from server.code.api.models_outcome import SHUNT_PASS_REASONS
from server.code.domain import hook_events
from tests.unit.schema_ddl import columns

_ENUM_VALUE = re.compile(r"'(\w+)' = (\d+)")
_PAGE = Path(__file__).resolve().parents[2] / "docs" / "features" / "code-index" / "agent-use.md"


def _enum(column: str) -> list[tuple[str, int]]:
    return [(name, int(n)) for name, n in _ENUM_VALUE.findall(columns("code_hook_events")[column])]


def test_the_ran_locally_reasons_are_the_pass_reasons_with_the_new_ones() -> None:
    new = {
        "changed_since_index",
        "index_base_unknown",
        "base_diff_capped",
        "repeat_allowed",
        "shunt_off",
    }
    # index_unanswered stays for an older plugin's code.outcome rows; no hook event uses it
    assert hook_events.RAN_LOCALLY_REASONS == SHUNT_PASS_REASONS - {"index_unanswered"} | new
    assert "index_unanswered" not in set().union(*hook_events.REASONS_BY_DECISION.values())


def test_each_decision_takes_its_own_reasons() -> None:
    assert set(hook_events.REASONS_BY_DECISION) == set(hook_events.DECISIONS)
    assert hook_events.REASONS_BY_DECISION["answered"] == {""}
    assert hook_events.REASONS_BY_DECISION["no_full_answer"] == {
        "index_timeout",
        "index_empty",
        "index_partial",
        "index_ambiguous",
        "index_error",
    }
    assert hook_events.REASONS_BY_DECISION["observed"] == {"refusal_unverified", "tool_follow"}
    sets = list(hook_events.REASONS_BY_DECISION.values())
    assert sum(map(len, sets)) == len(set().union(*sets)), "no reason serves two decisions"
    # a reason fits the table's LowCardinality column and the event's 48-character bound
    assert all(len(r) <= 48 for r in set().union(*sets))


def test_the_decisions_and_follows_are_the_table_s_enum_in_order() -> None:
    assert [name for name, _ in _enum("decision")] == list(hook_events.DECISIONS)
    assert [n for _, n in _enum("decision")] == [1, 2, 3, 4]
    # a hook answer's outcome is the highest follow-up by value
    assert _enum("follow") == [(name, n) for n, name in enumerate(hook_events.FOLLOWS)]


def test_the_agent_use_page_lists_every_event_field_and_reason() -> None:
    """The `events` description points at the page, so it names every field and, per
    decision, exactly the reasons it takes."""
    rows = dict(re.findall(r"^\| `(\w+)` +\| (.*?) +\|", _PAGE.read_text(), flags=re.M))
    assert set(hook_events.CodeHookEvent.model_fields) <= set(rows)
    for decision, reasons in hook_events.REASONS_BY_DECISION.items():
        assert {r.strip("'") for r in re.findall(r"`([^`]*)`", rows[decision])} == reasons
