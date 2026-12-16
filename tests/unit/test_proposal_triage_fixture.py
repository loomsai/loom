"""The labelled proposal set (`tests/fixtures/proposal_triage_set.json`) holds a case for
every code `memory.proposal_decide` documents, every advice reason has a rule that says
which served fields back it (`tests/fixtures/proposal_triage_rules.py`), and the results
page states the figures of the set's labels (`tests/fixtures/proposal_triage_table.py`).
The set's `recommendations` hold one case for each change a recommendation follows, and
the page lists them.
`tests/integration/test_proposal_triage_set.py` decides the set against a server."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.memory.domain import proposal_triage as triage
from server.memory.domain.curator_prompts import EVIDENCE_CHANGED, PROPOSAL_CHANGED
from server.memory.domain.proposal_advice import REASON_TITLES, STALE_AFTER_DAYS, advise
from tests.fixtures.proposal_triage_rules import RULES, unbacked
from tests.fixtures.proposal_triage_table import (
    BATCH,
    CHANGES,
    ONE_KEY,
    Table,
    read_page,
    read_recommendations,
    recommendation_rows,
    table,
)

ROOT = Path(__file__).resolve().parents[2]
SET: dict[str, Any] = json.loads(
    (ROOT / "tests" / "fixtures" / "proposal_triage_set.json").read_text("utf-8")
)
DOC = ROOT / "docs" / "features" / "memory" / "writing.md"
PAGE = ROOT / "docs" / "benchmarks" / "proposal-triage-set.md"

_NOW = datetime(2026, 3, 1, 12, 0, 0)
_POLICY = {"mode": "manual", "min_passes": 2, "max_fails": 0, "reject_after_fails": 3}
_UNREAD = "memory.proposals: usage_unread (the counters did not answer)"
_HELD = {
    "suite": "refunds",
    "revision": 1,
    "state": "missing",
    "passed": 0,
    "failed": 0,
    "unavailable": 0,
    "required": True,
}
# For each reason code: the served fields that make `advise` give it on a proposal that
# is otherwise untested, a day old and used once, and the same fields with what backs the
# code taken away. The note that backs `usage_unread` is on the answer, not the proposal.
_BACKED: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "policy_ready": ({"ready": "accept", "graded_passes": 2}, {"graded_passes": 0}),
    "policy_reject": ({"ready": "reject", "graded_fails": 3}, {"graded_fails": 0}),
    "contradicts_fact": ({"conflict_with": ["m-fact"], "flagged_total": 1}, {"flagged_total": 0}),
    "harm_reported": ({"harm_count": 1}, {"harm_count": 0}),
    "usage_unread": ({"used_count": 0}, {}),
    "sensitive": ({"sensitivity": "high"}, {"sensitivity": ""}),
    "checks_required": ({"checks": _HELD}, {"checks": None}),
    "policy_unmet": ({"graded_passes": 1}, {"graded_passes": 0}),
    "untested": ({}, {"graded_passes": 1}),
    "stale": (
        {"created_at": str(_NOW - timedelta(days=STALE_AFTER_DAYS)), "used_count": 0},
        {"used_count": 1},
    ),
    "proposal_changed": ({"graded_set_aside": 2}, {"graded_set_aside": 0}),
    "source_unavailable": (
        {
            "source": {
                "source_class": "extracted",
                "kind": "run",
                "refs": [],
                "state": "unavailable",
            }
        },
        {
            "source": {
                "source_class": "extracted",
                "kind": "run",
                "refs": ["r-1"],
                "state": "readable",
            }
        },
    ),
    "same_text_pending": (
        {"same_text_keys": ["refund_window_copy"], "same_text_total": 1},
        {"same_text_keys": [], "same_text_total": 0},
    ),
}
# Four cases whose table is worked out by hand below: two keys one reviewer accepts, one
# decided and one answering `changed`; one key a second person rejects; one key whose
# call is refused whole.
_FOUR: list[dict[str, Any]] = [
    {"by": "reviewer", "decision": "accept", "hash": "read", "code": ""},
    {"by": "reviewer", "decision": "accept", "hash": "read", "code": "changed"},
    {"by": "second", "decision": "reject", "hash": "listed", "code": ""},
    {"by": "bot", "decision": "accept", "hash": "read", "http": 403, "code": "AUTH_INSUFFICIENT"},
]
_FOUR_TABLE = Table(
    routes=((BATCH, 7, 1, 3, 3, 2), (ONE_KEY, 11, 4, 3, 4, 2)),
    decides=(("reviewer", "accept", 1, 2), ("second", "reject", 1, 1), ("bot", "accept", 0, 1)),
    undecided={"AUTH_INSUFFICIENT": 1, "changed": 1},
)
_FOUR_PAGE = """# A page

## Calls per route

| Route            | Calls | List | Read | Decide | Keys decided |
| ---------------- | ----- | ---- | ---- | ------ | ------------ |
| batch            | 7     | 1    | 3    | 3      | 2            |
| one key per call | 11    | 4    | 3    | 4      | 2            |

## Keys decided per decide call

| Sent by    | Decision | Keys decided | Keys sent |
| ---------- | -------- | ------------ | --------- |
| `reviewer` | accept   | 1            | 2         |
| `second`   | reject   | 1            | 1         |
| `bot`      | accept   | 0            | 1         |

## Undecided keys by code

| Code                | Keys |
| ------------------- | ---- |
| `AUTH_INSUFFICIENT` | 1    |
| `changed`           | 1    |

## What this does not measure

A reviewer's time.
"""


def _documented_codes() -> set[str]:
    """The `code` column of the table of results in the docs' proposals section."""
    lines = DOC.read_text("utf-8").splitlines()
    head = next(at for at, line in enumerate(lines) if line.startswith("| `code`"))
    codes: set[str] = set()
    for line in lines[head + 2 :]:
        if not line.startswith("|"):
            break
        cell = line.split("|")[1].strip().strip("`")
        codes.add("" if cell == '""' else cell)
    return codes


def test_every_code_of_the_table_has_a_case() -> None:
    """Fails when a code of the documented set has no case, when a case is labelled with
    a code the table does not hold, or when the table and the server's set differ."""
    documented = _documented_codes()
    assert documented == {"", triage.NOT_PROPOSED, triage.CHECKS_REQUIRED, *triage.REASONS}
    # A case with `http` labels a call refused whole, whose code is the error's.
    answered = [case for case in SET["cases"] if "http" not in case]
    labelled = {
        case[at] for case in answered for at in ("code", "replayed", "corrected") if at in case
    }
    assert sorted(documented - labelled) == []
    assert sorted(labelled - documented) == []
    assert all(case["http"] != 200 for case in SET["cases"] if "http" in case)


def test_every_reason_code_has_a_grounding_rule() -> None:
    """Fails when the server gives a reason code no rule checks, when a rule is left for
    a code the server no longer gives, or when a code with no rule passes as backed."""
    assert set(RULES) == set(REASON_TITLES)
    unknown = {**_listed(), "advice_reasons": [{"code": "made_up", "title": "Made up"}]}
    assert unbacked(unknown, {"policy": _POLICY}, _NOW) == ["made_up"]


def test_the_fixture_labels_every_new_case() -> None:
    """Fails when a case that seeds evidence or files its proposal under a user says
    nothing of what a listing serves for it, when a label names a person or a reason code
    the set does not hold, or when the narrowed person's token would not be narrowed."""
    people = SET["people"]
    for case in SET["cases"]:
        seeds_evidence = any({"graded", "conflict", "user_id"} & set(step) for step in case["seed"])
        assert ("listed" in case) == seeds_evidence, case["key"]
        for who, label in case.get("listed", {}).items():
            assert people.get(who), (case["key"], who)
            assert {"advice", "reasons"} <= set(label), (case["key"], who)
            assert set(label["reasons"]) <= set(REASON_TITLES), (case["key"], who)
    labelled = {who for case in SET["cases"] for who in case.get("listed", {})}
    assert labelled == {"reviewer", "narrowed"}
    assert people["narrowed"]["read_scope"] == "own_user"
    assert people["narrowed"]["read_user_id"]
    # The proposals the narrowed person is asked about are filed under that user.
    for case in SET["cases"]:
        if "narrowed" in case.get("listed", {}):
            users = {step["user_id"] for step in case["seed"] if "propose" in step}
            assert users == {people["narrowed"]["read_user_id"]}, case["key"]


def _listed(**served: Any) -> dict[str, Any]:
    """A proposal as a listing serves it: untested, a day old and used once, unless
    `served` says otherwise."""
    return {
        "ready": "",
        "graded_passes": 0,
        "graded_fails": 0,
        "graded_set_aside": 0,
        "conflict_with": [],
        "flagged_total": 0,
        "harm_count": 0,
        "used_count": 1,
        "sensitivity": "",
        "checks": None,
        "source": None,
        "same_text_keys": [],
        "same_text_total": 0,
        "created_at": str(_NOW - timedelta(days=1)),
        **served,
    }


def _advised(proposal: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
    """`proposal` with the reasons the server's `advise` gives for its fields."""
    checks, source = proposal["checks"], proposal["source"]
    _, reasons = advise(
        ready=proposal["ready"],
        graded_passes=proposal["graded_passes"],
        graded_fails=proposal["graded_fails"],
        conflicted=proposal["flagged_total"] > 0,
        harm_count=proposal["harm_count"],
        used_count=proposal["used_count"],
        sensitivity=proposal["sensitivity"],
        usage_read=not answer.get("degraded"),
        created_at=datetime.fromisoformat(proposal["created_at"]),
        now=_NOW,
        checks_held=bool(checks) and checks["required"] and checks["state"] != "satisfied",
        source_unavailable=bool(source) and source["state"] == "unavailable",
        same_text=proposal["same_text_total"] > 0,
        set_aside=proposal["graded_set_aside"],
    )
    return {**proposal, "advice_reasons": [reason._asdict() for reason in reasons]}


@pytest.mark.parametrize("code", list(REASON_TITLES))
def test_each_rule_agrees_with_advise(code: str) -> None:
    """Fails when `advise` gives a code for a proposal whose served fields do not satisfy
    the code's rule, or when a rule still answers true once the field that backs its code
    is taken away: the count zeroed, the list emptied, the note dropped."""
    served, taken_away = _BACKED[code]
    bare = {"policy": _POLICY}
    answer = {**bare, "degraded": [_UNREAD]} if code == "usage_unread" else bare
    proposal = _advised(_listed(**served), answer)
    assert code in [reason["code"] for reason in proposal["advice_reasons"]]
    # Every reason `advise` gave for this proposal is backed, the code in hand among them.
    assert unbacked(proposal, answer, _NOW) == []

    without = {**proposal, **taken_away}
    assert not RULES[code](without, bare, _NOW)
    assert code in unbacked(without, bare, _NOW)


def test_the_results_page_matches_the_table_of_the_labels() -> None:
    """Fails when a case is added or labelled anew and the page keeps its figures, or
    when a figure of the page is edited to one the labels do not give."""
    assert read_page(PAGE.read_text("utf-8")) == table(SET["cases"])


def test_the_table_counts_a_call_refused_whole_as_no_key_decided() -> None:
    """Fails when a route's calls, a decide call's keys or the undecided keys by code
    are counted by another rule than the one worked out here by hand."""
    assert table(_FOUR) == _FOUR_TABLE
    # A key that shares a batch call with a refused one is not decided by that call,
    # and is decided when it is sent alone.
    shared = [*_FOUR, {"by": "bot", "decision": "accept", "hash": "listed", "code": ""}]
    assert table(shared).decides[-1] == ("bot", "accept", 0, 2)
    assert [route[-1] for route in table(shared).routes] == [2, 3]


def test_a_page_row_that_is_not_a_count_is_refused() -> None:
    """Fails when the reader skips a table it cannot find, a row with a missing cell, a
    count written as a word or a row written twice: the page would show a figure nothing
    compares with the labels."""
    assert read_page(_FOUR_PAGE) == _FOUR_TABLE
    row = "| `changed`           | 1    |\n"
    broken = {
        "no '## Undecided keys by code' heading": _FOUR_PAGE.replace(
            "## Undecided keys", "## Keys"
        ),
        "not a row of 6 cells": _FOUR_PAGE.replace("| 7     | 1    |", "| 7     |"),
        "not a count": _FOUR_PAGE.replace("| 11    |", "| eleven |"),
        "a repeated row": _FOUR_PAGE.replace(row, row + row),
        "no rows under": _FOUR_PAGE.replace(row, "").replace(
            "| `AUTH_INSUFFICIENT` | 1    |\n", ""
        ),
    }
    for why, text in broken.items():
        with pytest.raises(ValueError, match=why):
            read_page(text)


# The fields a recommendation case states of the answer, by its `change`.
_EXPECTS = {
    "edit": {"withheld", "advice", "advice_reason", "set_aside", "calls"},
    "guide": {"withheld", "calls"},
    "none": {"served", "calls"},
    "reader": {"source_state", "refs", "advice_reason", "calls"},
}


def test_the_four_recommendation_cases_are_labelled() -> None:
    """Fails when one of the four changes has no case or more than one, when a case
    lacks a field of its `expect` or states one its test does not read, or when a label
    names a withheld reason or an advice reason the server does not give."""
    cases = SET["recommendations"]
    assert sorted(case["change"] for case in cases) == sorted(_EXPECTS)
    assert set(CHANGES) == set(_EXPECTS)
    assert len({case["id"] for case in cases}) == len(cases)
    described = SET["recommendation_fields"]
    assert set(described) == {"change", "expect"}
    for case in cases:
        assert set(case) == {"id", "about", "change", "expect"}, case["id"]
        expect = case["expect"]
        assert set(expect) == _EXPECTS[case["change"]], case["id"]
        if "advice_reason" in expect:
            assert expect["advice_reason"] in REASON_TITLES, case["id"]
        # The set says what each change and each stated field means.
        assert f"`{case['change']}`" in described["change"], case["id"]
        assert [at for at in expect if f"`{at}`" not in described["expect"]] == [], case["id"]
    # The two withheld cases tell a changed text from a changed guide.
    assert {case["expect"]["withheld"] for case in cases if "withheld" in case["expect"]} == {
        PROPOSAL_CHANGED,
        EVIDENCE_CHANGED,
    }


def test_the_results_page_lists_the_recommendation_cases() -> None:
    """Fails when a recommendation case is added or labelled anew and the page keeps its
    rows, or when a row of the page says something the labels do not."""
    assert read_recommendations(PAGE.read_text("utf-8")) == recommendation_rows(SET)
