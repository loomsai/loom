"""CH-free unit tests for the bi-temporal bench oracle.

Lives under bench/ (not tests/) so it travels with the harnesses it guards.
`make test-unit` collects it through `pytest bench`; it also runs alone:

    python bench/test_temporal_assertions.py     # standalone, exit 0/1

The harnesses need a live control plane, so only their pure core is tested,
decoupled from the integration suite.
"""

from __future__ import annotations

from datetime import datetime

from bench.fama_forgetting import CORPUS_RELATION, corpus_cases
from bench.temporal_assertions import (
    MemoryVersion,
    forgetting_violation,
    memory_version_as_of,
    step_field_ok,
    triple_visible_as_of,
)


def test_open_interval_always_visible() -> None:
    assert triple_visible_as_of(None, None, "2026-01-01")
    assert triple_visible_as_of("2020-01-01", None, "2026-01-01")
    # before the open interval starts -> not visible
    assert not triple_visible_as_of("2026-06-01", None, "2026-01-01")


def test_interval_is_half_open() -> None:
    vf, vt = "2022-01-01", "2024-01-01"
    # visible at valid_from, one second before valid_to, and strictly inside
    assert triple_visible_as_of(vf, vt, "2022-01-01")
    assert triple_visible_as_of(vf, vt, "2023-01-01")
    assert triple_visible_as_of(vf, vt, "2023-12-31T23:59:59Z")
    # gone at valid_to itself and after it
    assert not triple_visible_as_of(vf, vt, "2024-01-01")
    assert not triple_visible_as_of(vf, vt, "2024-01-02")
    # not yet before valid_from
    assert not triple_visible_as_of(vf, vt, "2021-12-31")


def test_handoff_instant_has_one_owner() -> None:
    handoff = "2026-11-01T00:00:00Z"
    for at, owner in (
        ("2026-10-31T23:59:59Z", "first"),
        (handoff, "second"),
        ("2026-11-02T00:00:00Z", "second"),
    ):
        first = triple_visible_as_of("2026-09-01T00:00:00Z", handoff, at)
        second = triple_visible_as_of(handoff, None, at)
        assert (first, second) == ((True, False) if owner == "first" else (False, True)), at


def test_forgetting_violation_only_after_close() -> None:
    # Acme employment closed 2024-01-01; surfacing it in 2025 is a
    # forgetting violation, surfacing it in 2023 is correct history.
    vf, vt = "2022-01-01", "2024-01-01"
    assert forgetting_violation(valid_from=vf, valid_to=vt, as_of="2025-06-01", surfaced=True)
    assert not forgetting_violation(valid_from=vf, valid_to=vt, as_of="2023-06-01", surfaced=True)
    # Not surfacing at all is a recall miss, not a forgetting violation.
    assert not forgetting_violation(valid_from=vf, valid_to=vt, as_of="2025-06-01", surfaced=False)
    # Surfacing the row at its own close instant is a violation too.
    assert forgetting_violation(valid_from=vf, valid_to=vt, as_of=vt, surfaced=True)
    # Still-open interval surfaced now -> never a violation.
    assert not forgetting_violation(valid_from=vf, valid_to=None, as_of="2026-06-01", surfaced=True)


FIRST = MemoryVersion(recorded_at=100, valid_at="2026-09-01T00:00:00Z")
SECOND = MemoryVersion(
    recorded_at=200, valid_at="2026-09-01T00:00:00Z", valid_to="2026-11-01T00:00:00Z"
)


def test_memory_version_follows_knowledge_time() -> None:
    at = "2026-12-01T00:00:00Z"
    # Before the second version was recorded the key was open-ended.
    assert memory_version_as_of([FIRST, SECOND], at, known_as_of=150) is FIRST
    # Current knowledge (and knowledge at the stamp itself) sees the closed version.
    assert memory_version_as_of([FIRST, SECOND], at) is None
    assert memory_version_as_of([FIRST, SECOND], "2026-10-01T00:00:00Z") is SECOND
    assert memory_version_as_of([FIRST, SECOND], "2026-10-01T00:00:00Z", known_as_of=200) is SECOND


def test_memory_version_none_when_nothing_known_or_interval_excludes() -> None:
    assert memory_version_as_of([FIRST, SECOND], "2026-10-01T00:00:00Z", known_as_of=99) is None
    assert memory_version_as_of([], "2026-10-01T00:00:00Z") is None
    # The newest known version has ended: an older open one does not answer for it.
    assert memory_version_as_of([FIRST, SECOND], "2026-11-01T00:00:00Z") is None
    # Before the interval starts.
    assert memory_version_as_of([FIRST], "2026-08-31T23:59:59Z") is None


def test_a_revision_that_starts_later_leaves_the_older_version_answering_before_it() -> None:
    # The server's `decide` skips a version that starts after `as_of`, so the older one
    # still answers for an earlier date.
    older = MemoryVersion(recorded_at=100, valid_at="2026-01-01T00:00:00Z")
    later = MemoryVersion(recorded_at=200, valid_at="2026-06-01T00:00:00Z")
    assert memory_version_as_of([older, later], "2026-03-01T00:00:00Z") is older
    assert memory_version_as_of([older, later], "2026-06-01T00:00:00Z") is later
    # An ended version reached first still answers "ended", not the one below it.
    ended = MemoryVersion(
        recorded_at=300, valid_at="2026-01-01T00:00:00Z", valid_to="2026-02-01T00:00:00Z"
    )
    assert memory_version_as_of([older, ended], "2026-03-01T00:00:00Z") is None


def test_datetime_and_string_inputs_interop() -> None:
    assert triple_visible_as_of(datetime(2022, 1, 1), datetime(2024, 1, 1), datetime(2023, 1, 1))
    # tz-aware 'Z' string must not raise mixing aware/naive
    assert triple_visible_as_of("2022-01-01T00:00:00Z", None, "2023-01-01T12:00:00Z")


def test_step_field_value_match_with_coercion() -> None:
    assert step_field_ok(
        expected_value=32,
        expected_state="value",
        observed_value=32.0,
        observed_state="value",
    )
    assert step_field_ok(
        expected_value="32",
        expected_state="value",
        observed_value=32,
        observed_state="value",
    )
    assert step_field_ok(
        expected_value="ClickHouse",
        expected_state="value",
        observed_value="clickhouse",
        observed_state="value",
    )
    assert not step_field_ok(
        expected_value=32,
        expected_state="value",
        observed_value=33,
        observed_state="value",
    )


def test_step_field_state_mismatch_and_cleared() -> None:
    # state mismatch always fails
    assert not step_field_ok(
        expected_value=1,
        expected_state="value",
        observed_value=1,
        observed_state="absent",
    )
    # cleared field: matched on state alone, value ignored
    assert step_field_ok(
        expected_value=None,
        expected_state="absent",
        observed_value="stale",
        observed_state="absent",
    )
    assert step_field_ok(
        expected_value=None,
        expected_state="unknown",
        observed_value=None,
        observed_state="unknown",
    )


def test_corpus_cases_sit_inside_and_after_their_interval() -> None:
    from server.memory.domain.graph_quality import canonical_entity_text, is_single_valued_relation

    cases = corpus_cases(100)
    assert len({c.case_id for c in cases}) == 100
    for c in cases:
        # The old value's interval is [opened_at, closed_at]: one read inside it,
        # one strictly after it.
        assert triple_visible_as_of(c.opened_at, c.closed_at, c.as_of_within)
        assert not triple_visible_as_of(c.opened_at, c.closed_at, c.as_of_after)
        assert forgetting_violation(
            valid_from=c.opened_at, valid_to=c.closed_at, as_of=c.as_of_after, surfaced=True
        )
        assert c.relation == CORPUS_RELATION and c.old_object != c.new_object
        # facts.list is asked for the names as the triple stores them.
        for name in (c.subject, c.old_object, c.new_object):
            assert canonical_entity_text(name) == name
    # A relation that is not single-valued never closes the old interval.
    assert is_single_valued_relation(CORPUS_RELATION)


def test_one_instant_in_two_offsets_reads_the_same_version() -> None:
    adr_01 = MemoryVersion(
        recorded_at=100, valid_at="2026-09-01T00:00:00Z", valid_to="2026-11-01T00:00:00Z"
    )
    before = ("2026-10-31T23:30:00Z", "2026-11-01T00:30:00+01:00")
    after = ("2026-11-01T00:30:00Z", "2026-11-01T01:30:00+01:00")
    for spelling in before:
        assert memory_version_as_of([adr_01], spelling) == adr_01
        assert memory_version_as_of([adr_01], datetime.fromisoformat(spelling)) == adr_01
    for spelling in after:
        assert memory_version_as_of([adr_01], spelling) is None
        assert memory_version_as_of([adr_01], datetime.fromisoformat(spelling)) is None


def _main() -> int:
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS {name}")
            except AssertionError as e:  # pragma: no cover - smoke path
                failures += 1
                print(f"  FAIL {name}: {e}")
    print(f"{'OK' if not failures else 'FAILED'}: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_main())
