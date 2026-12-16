"""Every op either answers a time field with a coverage block or refuses the field.

The time fields are `known_as_of`, `as_of` and `as_of_basis`. An op whose input has one
returns the shared `Coverage` block when it is sent; any other op refuses the three names
through the transport guard. The tests walk the registry, so an op added later that takes
a time field and says nothing about what it did with it fails here.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.operations.registry import ALL_OPERATIONS
from server.transport.arg_check import PAST_TIME_FIELDS, past_time_refusal
from server.transport.lean_results import coverage_field

# The ops whose input has a time field and whose answer carries no coverage block, each
# with the reason. A new entry needs its reason here and in the pull request that adds it.
NO_COVERAGE: dict[str, str] = {
    "namespace.rollback": "a write: its required `as_of` is the instant it restores to",
    "memory.search_trace": (
        "its input is the search's, and its handler refuses every time field with "
        "PAST_TIME_UNSUPPORTED: it scores today's vectors"
    ),
    "code.changed_paths": (
        "its `as_of` is a commit, not a time: the indexed commit the paths are compared with"
    ),
}


def _time_fields(op: Any) -> list[str]:
    return [name for name in PAST_TIME_FIELDS if name in op.input_model.model_fields]


def test_every_op_with_a_time_field_returns_coverage() -> None:
    """Fails when an op's input has a time field and its output has no field of the
    shared `Coverage` type, unless the table above names it with a reason; and when the
    table names an op that has no time field any more, or one that has the block."""
    silent = sorted(
        op.name
        for op in ALL_OPERATIONS
        if _time_fields(op)
        and coverage_field(op.output_model) is None
        and op.name not in NO_COVERAGE
    )
    assert silent == [], f"take a time field and return no coverage block: {silent}"
    by_name = {op.name: op for op in ALL_OPERATIONS}
    for name, reason in NO_COVERAGE.items():
        assert reason
        assert name in by_name, f"{name} is not a served op"
        assert _time_fields(by_name[name]), f"{name} has no time field: drop its entry"
        assert coverage_field(by_name[name].output_model) is None, (
            f"{name} has the block: drop its entry"
        )


def test_knowledge_get_passes_by_type_not_by_name() -> None:
    """`knowledge.get` holds the block in `history_coverage`; its `coverage` field is the
    extraction's report and is not the shared type."""
    op = next(op for op in ALL_OPERATIONS if op.name == "knowledge.get")
    assert coverage_field(op.output_model) == "history_coverage"


@pytest.mark.parametrize("field", PAST_TIME_FIELDS)
def test_every_op_without_a_time_field_refuses_one(field: str) -> None:
    """For every op whose input lacks `field`, the transport guard answers
    PAST_TIME_UNSUPPORTED and names the field; an op that has it is not refused."""
    for op in ALL_OPERATIONS:
        detail = past_time_refusal(op, {field: "2030-01-01T00:00:00Z"})
        fields = op.input_model.model_fields
        extra = op.input_model.model_config.get("extra")
        if field in fields or extra == "allow":
            assert detail is None, op.name
            continue
        assert detail is not None, f"{op.name} drops {field}"
        assert detail["code"] == "PAST_TIME_UNSUPPORTED" and detail["unsupported_args"] == [field]


def test_edited_since_table_covers_the_registry() -> None:
    """The drivers that edit content after a record time and read at it
    (`tests/integration/test_time_fields_registry.py`) are exactly the ops whose input
    has `known_as_of`: an op that gains the field needs a driver, and a driver of an op
    that lost it is dropped."""
    from tests.integration.test_time_fields_registry import EDITED_SINCE

    asked = {op.name for op in ALL_OPERATIONS if "known_as_of" in op.input_model.model_fields}
    assert set(EDITED_SINCE) == asked


# The ops with a coverage block that the clients do not check, each with the reason.
CLIENT_UNCHECKED: dict[str, str] = {
    "tracker.duplicate_check": (
        'its `as_of` is a string that is "" for now, which a client that tests the '
        "field for null would take as a time that was sent"
    ),
}


def test_client_check_covers_the_registry() -> None:
    """The ops the clients check for a missing block are the ops with a time field, less
    the ones the two tables above name."""
    from scripts.codegen.common import past_time_ops

    asked = {op.name for op in ALL_OPERATIONS if _time_fields(op)}
    assert set(past_time_ops()) == asked - set(NO_COVERAGE) - set(CLIENT_UNCHECKED)
    by_name = {op.name: op for op in ALL_OPERATIONS}
    for name in CLIENT_UNCHECKED:
        fields = by_name[name].input_model.model_fields
        assert all(fields[f].annotation is str for f in _time_fields(by_name[name])), name


def test_the_graph_and_tracker_reads_answer_a_date_with_todays_block() -> None:
    """A read that filters today's state by a date says so: its kind is below `exact`,
    the one gap is `todays`, and the answer is never complete."""
    from datetime import UTC, datetime

    from server.core.past_time import KindCoverage, kind_coverage, todays_coverage

    now = datetime(2030, 6, 1, tzinfo=UTC)
    then = datetime(2030, 1, 1, tzinfo=UTC)
    graph = todays_coverage(
        then, namespace="n", kind=kind_coverage("graph"), todays=["graph"], now=now
    )
    assert graph.clock == "world" and graph.as_of == then and graph.record_defaulted is True
    assert graph.complete is False
    assert [(g.kind, g.reason) for g in graph.gaps] == [("graph", "todays")]
    assert (graph.kinds[0].kind, graph.kinds[0].level) == ("graph", "today_only")
    assert {k.level for k in graph.kinds[1:]} == {"none"} and all(k.reason for k in graph.kinds)
    assert "Graph is today's." in graph.summary
    tracker = todays_coverage(
        then,
        namespace="t",
        kind=KindCoverage(kind="tracker", level="identified", reason="as of the instant"),
        todays=["ranking", "vectors", "access", "title"],
        now=now,
    )
    assert tracker.kinds[0].level == "identified" and tracker.complete is False
    assert "Ranking, vectors and title are today's." in tracker.summary
