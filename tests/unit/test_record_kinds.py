"""The kinds of development knowledge are declared once (`record_kinds`), a row's state is
read from its own tags, and the SQL twins of that read are built from the same constants."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from server.memory.api.models_kinds import KindState, kind_state
from server.memory.domain import record_kinds as rk
from server.memory.domain.memory_types import (
    DEFINITION,
    JUDGED_ALONE_TYPES,
    KEY_IDENTIFIED_TYPES,
    KIND_TYPES,
    judged_alone,
)
from tests.unit.kinds_rows import TAG_CASES, head, row


def test_kinds_are_the_kind_types() -> None:
    assert set(rk.KINDS) == KIND_TYPES
    assert all(spec.schema == spec.kind == name for name, spec in rk.KINDS.items())
    assert rk.NON_DECISION_KINDS == KIND_TYPES - {"decision"}


def test_key_identified_types_hold_every_kind() -> None:
    assert KIND_TYPES | {DEFINITION} == KEY_IDENTIFIED_TYPES


def test_judged_alone_types_are_the_three_kinds_and_definition() -> None:
    assert JUDGED_ALONE_TYPES == rk.NON_DECISION_KINDS | {DEFINITION}
    assert judged_alone(row("experiment")) and judged_alone(head("hypothesis"))
    assert not judged_alone(row("decision")) and not judged_alone({"memory_type": None})


@pytest.mark.parametrize(
    ("memory_type", "tags", "state"),
    [
        ("semantic", ["kind-status:refuted"], None),
        ("requirement", [], rk.State("requirement", "")),
        ("requirement", ["kind-status:open"], rk.State("requirement", "")),
        ("hypothesis", [], rk.State("hypothesis", "open")),
        (
            "hypothesis",
            [
                "kind-status:refuted",
                "kind-status-by:exp:ledger-latency",
                "kind-status-on:2026-12-14",
            ],
            rk.State("hypothesis", "refuted", "exp:ledger-latency", "2026-12-14"),
        ),
        (
            "experiment",
            ["kind-status:planned", "kind-status-by:writer"],
            rk.State("experiment", "planned"),
        ),
        (
            "requirement",
            ["set-aside:scope", "set-aside-on:2026-12-15", "set-aside-note:not this quarter"],
            rk.State(
                "requirement",
                "",
                set_aside=rk.SetAsideFacts("scope", "not this quarter", "2026-12-15"),
            ),
        ),
    ],
)
def test_state_of_reads_each_case(
    memory_type: str, tags: list[str], state: rk.State | None
) -> None:
    assert rk.state_of(memory_type, tags) == state


def test_a_decision_reads_its_stage() -> None:
    assert rk.state_of("decision", ["decision", "decision:proposed"]) == rk.State(
        "decision", "proposed"
    )
    assert rk.state_of("decision", ["decision"]) == rk.State("decision", "decided")
    # A decision's status comes from its stage tag, never from a status tag.
    assert rk.state_of("decision", ["kind-status:proposed"]) == rk.State("decision", "decided")


def test_a_decision_serves_kind_state_only_when_set_aside() -> None:
    assert kind_state("decision", ["decision", "decision:proposed"]) is None
    assert kind_state("semantic", ["set-aside:priority"]) is None
    served = kind_state(
        "decision", ["decision:proposed", "set-aside:priority", "set-aside-on:2026-12-15"]
    )
    assert served is not None and served.model_dump(mode="json") == {
        "kind": "decision",
        "status": "proposed",
        "status_by": "",
        "status_on": "",
        "set_aside": {"reason": "priority", "note": "", "on": "2026-12-15"},
    }
    assert kind_state("experiment", []) == KindState(kind="experiment", status="done")


def test_an_unknown_status_reads_the_default() -> None:
    assert rk.state_of("hypothesis", ["kind-status:maybe"]) == rk.State("hypothesis", "open")
    assert rk.state_of("experiment", ["kind-status:refuted"]) == rk.State("experiment", "done")


def test_an_untagged_experiment_reads_done() -> None:
    assert rk.state_of("experiment", ["tried"]) == rk.State("experiment", "done")


def test_refuted_wins_over_set_aside() -> None:
    state = rk.state_of("hypothesis", ["kind-status:refuted", "set-aside:scope"])
    assert state is not None and state.set_aside is not None
    assert rk.pursuit(state) == "refuted"
    assert rk.pursuit(rk.state_of("hypothesis", ["set-aside:scope"])) == "set_aside"
    assert rk.pursuit(None) == ""


def test_an_unknown_set_aside_reason_reads_other() -> None:
    state = rk.state_of("experiment", ["set-aside:dropped", "set-aside-note:too slow"])
    assert state is not None and state.set_aside == rk.SetAsideFacts("other", "too slow", "")


@pytest.mark.parametrize(("memory_type", "tags", "state", "cause"), TAG_CASES)
def test_state_value_and_cause_value_match_the_table(
    memory_type: str, tags: list[str], state: str, cause: str
) -> None:
    assert rk.state_value(memory_type, tags) == state
    assert rk.cause_value(memory_type, tags) == cause


def test_sql_twins_name_only_constants() -> None:
    twins = [rk.state_sql(), rk.cause_sql("m"), rk.not_current_sql(), rk.NOT_CURRENT_SQL]
    text = " ".join(twins)
    for prefix in (rk.STATUS, rk.STATUS_BY, rk.SET_ASIDE, rk.SET_ASIDE_NOTE):
        assert f"'{prefix}'" in text
    offsets = {len(p) + 1 for p in (rk.STATUS, rk.STATUS_BY, rk.SET_ASIDE, rk.SET_ASIDE_NOTE)}
    assert {int(n) for n in re.findall(r"\b\d+\b", text)} <= offsets
    assert "m.tags" in rk.cause_sql("m") and "m.memory_type" in rk.cause_sql("m")
    assert rk.NOT_CURRENT_SQL == rk.not_current_sql()


HEAD = ["fast", "kind-status:supported", "kind-status-by:exp:A", "set-aside:scope"]


def test_carry_state_drops_reserved_caller_tags_in_any_case() -> None:
    new = ["Kind-Status:refuted", "set-aside:priority", "SET-ASIDE-NOTE:x", "slow"]
    assert rk.carry_state(new, []) == ["slow"]
    assert not any(rk.is_reserved(t) for t in rk.carry_state(new, ["fast"]))


def test_carry_state_keeps_the_heads_reserved_tags_with_their_case() -> None:
    carried = rk.carry_state(["Kind-Status:refuted", "set-aside:priority", "slow"], HEAD)
    assert carried == ["slow", "kind-status:supported", "kind-status-by:exp:A", "set-aside:scope"]


def test_carry_state_drops_a_mixed_case_reserved_head_tag() -> None:
    assert rk.carry_state([], ["Kind-Status:open", "kind-status:refuted"]) == [
        "kind-status:refuted"
    ]


def test_a_state_writer_replaces_only_its_own_family() -> None:
    new = ["kind-status:refuted", "kind-status-by:writer", "set-aside:priority"]
    with rk.state_writer(rk.STATUS_FAMILY):
        carried = rk.carry_state(new, HEAD)
    assert carried == ["kind-status:refuted", "kind-status-by:writer", "set-aside:scope"]
    with rk.state_writer(rk.SET_ASIDE_FAMILY):
        carried = rk.carry_state(new, HEAD)
    assert carried == ["set-aside:priority", "kind-status:supported", "kind-status-by:exp:A"]
    # Outside it, the caller owns no prefix again.
    assert rk.carry_state(new, HEAD) == HEAD[1:]


def test_carry_state_keeps_plain_tags_in_order_once() -> None:
    assert rk.carry_state(["b", "a", "b", "c"], ["a", "set-aside:scope", "set-aside:scope"]) == [
        "b",
        "a",
        "c",
        "set-aside:scope",
    ]


def test_holds_reserved_and_reserved_sql_read_exact_case() -> None:
    assert rk.holds_reserved(["x", "set-aside-on:2026-12-15"])
    assert not rk.holds_reserved(["Set-Aside:scope", "kind-statusx"])
    sql = rk.reserved_sql("m")
    assert "m.tags" in sql and all(f"startsWith(t, '{p}')" in sql for p in rk.RESERVED)


@pytest.mark.parametrize(
    ("kind", "fields", "text"),
    [
        (
            "requirement",
            {"statement": "Keep p99 under 50 ms", "source": "SLA"},
            "Keep p99 under 50 ms\nSource: SLA",
        ),
        (
            "hypothesis",
            {
                "claim": "The cache is cold",
                "refutation_criterion": "hit rate > 0.9",
                "rationale": " ",
            },
            "The cache is cold\nShown wrong if: hit rate > 0.9",
        ),
        (
            "experiment",
            {"tried": "Warm the cache", "result": "p99 halved"},
            "Tried: Warm the cache\nResult: p99 halved",
        ),
    ],
)
def test_row_text_writes_each_given_field_after_its_label(
    kind: str, fields: dict[str, str], text: str
) -> None:
    assert rk.row_text(kind, fields) == text


def test_every_kind_has_schema_fields_that_row_text_reads() -> None:
    assert set(rk.SCHEMA_FIELDS) == KIND_TYPES
    for kind in rk.NON_DECISION_KINDS:
        names = {f["name"] for f in rk.SCHEMA_FIELDS[kind]}
        assert {"name"} | {n for n, _ in rk._ROW_LINES[kind]} <= names


HYP = rk.KINDS["hypothesis"]
T0 = datetime(2026, 12, 14, 9, 30, tzinfo=UTC)


def _exp(key: str, outcome: str, at: datetime = T0, relation: str = "") -> rk.Assessment:
    return rk.Assessment("experiment", key, relation or outcome, outcome, at, "agent:a")


def _writer(outcome: str, at: datetime = T0) -> rk.Assessment:
    return rk.Assessment("writer", "", "", outcome, at, "user:maya")


def test_record_key_uses_the_callers_key() -> None:
    assert rk.record_key(HYP, "  hyp:mine ", "Some name") == "hyp:mine"


def test_record_key_slugs_the_name_under_the_prefix() -> None:
    assert rk.record_key(HYP, "", "Ledger latency: p99 < 50 ms?") == "hyp:ledger-latency-p99-50-ms"
    assert rk.record_key(rk.KINDS["requirement"], "", "Résumé für Café") == "req:resume-fur-cafe"
    # No letter or digit to key on, and no key: none.
    assert rk.record_key(HYP, " ", "?! — 日本") == ""


def test_slug_cuts_at_a_dash_under_64() -> None:
    words = " ".join(["latency"] * 12)
    cut = rk.slug(words)
    assert len(cut) <= rk.SLUG_CHARS and cut == "-".join(["latency"] * 8)
    assert rk.slug("x" * 80) == "x" * rk.SLUG_CHARS


def test_status_from_takes_the_latest() -> None:
    later = T0 + timedelta(hours=1)
    win = rk.status_from([_exp("exp:a", "refuted"), _exp("exp:b", "supported", later)])
    assert win is not None and (win.key, win.outcome) == ("exp:b", "supported")


def test_status_from_breaks_a_tie_refuted_first() -> None:
    win = rk.status_from([_exp("exp:a", "supported"), _exp("exp:b", "refuted"), _writer("open")])
    assert win is not None and (win.key, win.outcome) == ("exp:b", "refuted")
    # At one instant and one outcome, an experiment over the writer, then the first key.
    win = rk.status_from([_writer("refuted"), _exp("exp:b", "refuted"), _exp("exp:a", "refuted")])
    assert win is not None and win.key == "exp:a"
    # A key that another key extends sorts first, in either order given.
    for told in (["exp:ab", "exp:a"], ["exp:a", "exp:ab"]):
        win = rk.status_from([_exp(k, "refuted") for k in told])
        assert win is not None and win.key == "exp:a"


def test_tests_assesses_nothing() -> None:
    assert rk.EVIDENCE["tests"] is None and rk.EVIDENCE_RELATIONS == set(rk.EVIDENCE)
    assert rk.status_from([_exp("exp:a", "", relation="tests")]) is None
    win = rk.status_from([_exp("exp:a", "supported"), _exp("exp:b", "", T0 + timedelta(1))])
    assert win is not None and win.key == "exp:a"


def test_a_writers_later_status_overrides_an_experiment() -> None:
    win = rk.status_from([_exp("exp:a", "refuted"), _writer("supported", T0 + timedelta(1))])
    assert win is not None and (win.source, win.outcome) == ("writer", "supported")


@pytest.mark.parametrize(
    ("stated", "outcome"),
    [
        ("open", "open"),
        ("supported", "supported"),
        ("refuted", "refuted"),
        ("", None),
        ("maybe", None),
        ("Refuted", None),
    ],
)
def test_only_a_status_a_hypothesis_takes_assesses_its_row(
    stated: str, outcome: str | None
) -> None:
    # An older build can store any value under a schema registered without the enum.
    record = json.dumps({"stated_status": stated, "stated_at": T0.isoformat(), "stated_by": "x"})
    told = rk.writer_assessment(record, T0)
    assert (told.outcome if told else None) == outcome


def test_no_assessment_reads_open() -> None:
    assert rk.status_from([]) is None
    tags = rk.with_status(["fast", "kind-status:refuted", "kind-status-by:exp:a"], None)
    assert tags == ["fast"]
    state = rk.state_of("hypothesis", tags)
    assert state is not None and (state.status, state.status_by) == ("open", "")


def test_with_status_replaces_only_the_status_family() -> None:
    head = ["fast", "kind-status:open", "kind-status-on:2026-01-01", "set-aside:scope"]
    late = T0.astimezone(timezone(timedelta(hours=-10))).replace(day=13, hour=20)
    assert rk.with_status(head, _exp("exp:Latency-Run", "refuted", late)) == [
        "fast",
        "set-aside:scope",
        "kind-status:refuted",
        "kind-status-by:exp:Latency-Run",
        # The UTC day of the assessment.
        "kind-status-on:2026-12-14",
    ]
    assert rk.with_status(head, _writer("supported"))[-2:] == [
        "kind-status-by:writer",
        "kind-status-on:2026-12-14",
    ]


def test_with_set_aside_replaces_the_family() -> None:
    head = ["fast", "kind-status:refuted", "set-aside:priority", "set-aside-on:2026-12-01"]
    on = date(2026, 12, 15)
    assert rk.with_set_aside(head, "premise", "hyp:ledger-latency", on) == [
        "fast",
        "kind-status:refuted",
        "set-aside:premise",
        "set-aside-on:2026-12-15",
        "set-aside-note:hyp:ledger-latency",
    ]
    # No note, no note tag; an old note goes with its family.
    noted = [*head, "set-aside-note:infra budget cut"]
    assert rk.with_set_aside(noted, "scope", "", on) == [
        "fast",
        "kind-status:refuted",
        "set-aside:scope",
        "set-aside-on:2026-12-15",
    ]
    # Set aside again for the same reason with the same note: unchanged, its day kept.
    assert rk.with_set_aside(head, "priority", "", on) == head
    assert rk.with_set_aside(noted, "priority", "infra budget cut", on) == noted
    assert rk.with_set_aside(noted, "priority", "", on)[-1] == "set-aside-on:2026-12-15"


def test_without_set_aside_keeps_the_status() -> None:
    head = [
        "fast",
        "kind-status:supported",
        "kind-status-by:exp:cache-run",
        "set-aside:other",
        "set-aside-on:2026-12-15",
        "set-aside-note:waiting on the vendor",
    ]
    assert rk.without_set_aside(head) == [
        "fast",
        "kind-status:supported",
        "kind-status-by:exp:cache-run",
    ]
    assert rk.without_set_aside(["fast"]) == ["fast"]
    state = rk.state_of("hypothesis", rk.without_set_aside(head))
    assert state is not None and (state.status, state.set_aside) == ("supported", None)


def test_clean_note_folds_whitespace_and_cuts_to_300() -> None:
    assert rk.clean_note("  infra\tbudget\n\n cut \u2028now ") == "infra budget cut now"
    # Control characters go; the words either side stay apart only where a space was.
    assert rk.clean_note("budget\x00cut \x07 now") == "budgetcut now"
    assert rk.clean_note(" \n\t ") == ""
    long = "word " * 100
    cut = rk.clean_note(long)
    assert len(cut) <= rk.NOTE_CHARS == 300 and not cut.endswith(" ")
    assert cut == long[:300].rstrip()


@pytest.mark.parametrize(
    ("evidence", "target", "reached"),
    [
        (("-", "-"), ("-", "-"), True),
        (("u1", "s1"), ("-", "-"), True),
        (("u1", "-"), ("u1", "-"), True),
        (("u1", "s1"), ("u1", "-"), True),
        (("-", "-"), ("u1", "-"), False),
        (("u2", "-"), ("u1", "-"), False),
        (("u1", "s1"), ("u1", "s1"), True),
        (("u1", "-"), ("u1", "s1"), False),
        (("u1", "s2"), ("u1", "s1"), False),
    ],
)
def test_reaches_follows_who_reads_the_hypothesis(
    evidence: tuple[str, str], target: tuple[str, str], reached: bool
) -> None:
    assert rk.reaches(evidence, target) is reached
