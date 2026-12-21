"""The checks' results: merged by code in item order, the state they put a registration in,
and their stored and answered form."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from server.live.domain import checks
from server.live.domain.checks import CHECK_ITEMS, CheckItem, CheckResult, result

_OK = [result("host", True), result("tls", True), result("login", True)]


def test_merge_replaces_by_code_and_keeps_item_order() -> None:
    golden = result("golden", True, operation="by_day")
    merged = checks.merge([golden, result("tls", False)], _OK)
    assert [r.code for r in merged] == ["host", "tls", "login", "golden"]
    assert merged[1].ok and merged[-1] == golden


@pytest.mark.parametrize(
    ("results", "spec_ready", "state"),
    [
        ([*_OK, result("golden", True)], True, "ready"),
        ([*_OK, result("golden", True)], False, "pending"),
        (_OK, True, "pending"),
        ([*_OK[:2], result("login", False)], True, "refused"),
        ([*_OK, result("golden", False)], True, "refused"),
    ],
)
def test_registration_state(results: list[CheckResult], spec_ready: bool, state: str) -> None:
    assert checks.registration_state(results, spec_ready=spec_ready) == state


def test_stored_items_read_back_as_results() -> None:
    results = [*_OK, result("golden", True, operation="by_day", subject="db.events")]
    assert checks.results_of(json.dumps(checks.items_of(results, login="reader"))) == results
    assert checks.results_of("") == []


def test_a_stored_result_takes_its_codes_item_number() -> None:
    # A golden check stored as item 11 merges after the profile item, which is 11 now.
    stored = [{"code": "golden", "ok": True, "item": 11}, {"code": "x", "ok": True, "item": 3}]
    [golden, unknown] = checks.results_of(json.dumps(stored))
    assert golden.item == CHECK_ITEMS["golden"].number == 12
    assert unknown.item == 3
    merged = checks.merge([golden], [checks.profile_result("live_work", True)])
    assert [r.code for r in merged] == ["profile", "golden"]


def test_refusal_text_is_one_fixed_sentence_per_failure() -> None:
    failing = [
        result("host", False, detail="db.example.com does not resolve"),
        result("login", False, detail=checks.LOGIN_REFUSED),
    ]
    assert checks.refusal_text(failing) == (
        "The host is refused: db.example.com does not resolve. The target refused the login."
    )
    assert checks.refusal_text(_OK) == ""


def test_items_name_the_title_when_passing_and_the_refusal_when_failing() -> None:
    [ok, failed] = checks.items_of([result("host", True), result("tls", False)])
    assert ok == {
        "item": 1,
        "code": "host",
        "ok": True,
        "sentence": CHECK_ITEMS["host"].title,
        "statement": "",
        "operation": "",
        "subject": "",
    }
    assert failed["item"] == 2 and failed["sentence"] == CHECK_ITEMS["tls"].refusal


@pytest.mark.parametrize(
    ("login", "subject", "statement"),
    [
        ("reader", "db.events", "GRANT SELECT ON db.events TO reader"),
        ("we'ird", "db.events", "GRANT SELECT ON db.events TO <login>"),
        ("two words", "not a table", "GRANT SELECT ON <db>.<table> TO <login>"),
    ],
)
def test_a_fix_statement_is_filled_only_with_plain_identifiers(
    monkeypatch: pytest.MonkeyPatch, login: str, subject: str, statement: str
) -> None:
    probe = CheckItem(
        "objects",
        10,
        "Every object is readable",
        "An object is not readable.",
        "GRANT SELECT ON <db>.<table> TO <login>",
    )
    monkeypatch.setitem(CHECK_ITEMS, "objects", probe)  # type: ignore[index]
    [item] = checks.items_of([CheckResult("objects", False, subject=subject, item=10)], login=login)
    assert item["statement"] == statement
    [passing] = checks.items_of([replace(CheckResult("objects", True, item=10))], login=login)
    assert passing["statement"] == ""
