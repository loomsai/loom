"""The whole-identifier rule, the decoy test, and the identifier verdict every identifier
gate reads: a query reduced to a case of addresses and ranks, and cells of cases judged
against the recall floor, with decoys gated only when asked."""

from __future__ import annotations

import pytest
from loom.parity.identifiers import (
    IdentifierCase,
    identifier_case,
    identifier_verdict,
    is_decoy,
    whole_identifier_match,
)


@pytest.mark.parametrize("text", ["x-ab-12", "X-AB-12", "(x-ab-12)", "see x-ab-12."])
def test_a_whole_identifier_matches_in_any_case_and_beside_punctuation(text: str) -> None:
    assert whole_identifier_match(text, "x-ab-12")
    assert not is_decoy(text, "x-ab-12")


@pytest.mark.parametrize("text", ["x-ab-123", "xx-ab-12", "x-ab-12.5"])
def test_an_identifier_inside_a_longer_one_is_a_decoy(text: str) -> None:
    assert not whole_identifier_match(text, "x-ab-12")
    assert is_decoy(text, "x-ab-12")


def test_a_colon_or_dot_joins_an_identifier_only_before_a_letter_or_digit() -> None:
    assert is_decoy("restart svc:alpha-7.5 first", "svc:alpha-7")
    assert whole_identifier_match("restart svc:alpha-7: first", "svc:alpha-7")
    assert whole_identifier_match("x-ab-123 and later x-ab-12 too", "x-ab-12")


def test_an_absent_identifier_is_neither_a_match_nor_a_decoy() -> None:
    assert not whole_identifier_match("nothing here", "x-ab-12")
    assert not is_decoy("nothing here", "x-ab-12")


def test_a_case_records_misses_and_decoys_by_rank() -> None:
    got = [("doc:i2-a", "a names x-ab-12"), ("doc:i2-b", "x-ab-12"), ("doc:i2-z", "x-ab-123")]
    case = identifier_case("i2", ["x-ab-12"], ["doc:i2-a", "doc:i2-b", "doc:i2-c"], got)
    assert case.recall == pytest.approx(2 / 3)
    assert case.misses == ((3, "doc:i2-c"),)
    assert case.decoys == ((3, "doc:i2-z", 0),)


def test_an_expected_document_holding_the_longer_identifier_is_not_a_decoy() -> None:
    case = identifier_case("q", ["x-ab-12"], ["doc:a"], [("doc:a", "x-ab-123")])
    assert case.recall == 1.0
    assert case.decoys == ()


def test_a_citation_is_read_for_decoys_and_never_counts_as_found() -> None:
    case = identifier_case(
        "q", ["x-ab-12"], ["doc:a"], [], cited=[("doc:a", "x-ab-12"), ("doc:z", "x-ab-120")]
    )
    assert case.recall == 0.0
    assert case.misses == ((1, "doc:a"),)
    assert case.decoys == ((0, "doc:z", 0),)


def test_a_case_without_expected_documents_has_no_recall_and_keeps_no_text() -> None:
    sentinel = "private passage text"
    case = identifier_case("q", ["x-ab-12"], [], [("doc:z", f"{sentinel} x-ab-123")])
    assert case.recall is None
    assert sentinel not in repr(case)


def _case(recall: float | None, decoys: int = 0) -> IdentifierCase:
    return IdentifierCase("q", recall, (), tuple((1, "doc:z", 0) for _ in range(decoys)))


def test_a_cell_fails_on_its_mean_recall() -> None:
    v = identifier_verdict({"bot/identifier_only": [_case(1.0), _case(2 / 3)]}, gate_decoys=False)
    assert v.verdict == "fail"
    (cell,) = v.cells
    assert (cell.measured, round(cell.recall or 0, 4), cell.verdict) == (2, 0.8333, "fail")


def test_cells_with_nothing_measured_are_not_applicable() -> None:
    v = identifier_verdict({"bot/identifier_only": [_case(None)]}, gate_decoys=True)
    assert (v.verdict, v.cells[0].verdict) == ("not_applicable", "not_applicable")
    assert identifier_verdict({}, gate_decoys=True).verdict == "not_applicable"


def test_decoys_are_counted_always_and_fail_only_when_gated() -> None:
    cells = {"bot/identifier_with_meaning": [_case(1.0, decoys=1)], "person/x": [_case(None)]}
    open_ = identifier_verdict(cells, gate_decoys=False)
    assert (open_.verdict, open_.decoys, open_.decoys_gated) == ("pass", 1, False)
    gated = identifier_verdict(cells, gate_decoys=True)
    assert (gated.verdict, gated.decoys, gated.decoys_gated) == ("fail", 1, True)


@pytest.mark.parametrize(
    ("found_expected", "verdict"),
    [
        ([(3, 3), (2, 2)], "pass"),  # pooled 5 of 5
        ([(3, 3), (1, 2)], "fail"),  # pooled 4 of 5
        ([(0, 0), (2, 2)], "pass"),  # a query with nothing expected is not measured
        ([(0, 1)], "fail"),
    ],
)
def test_a_cell_passes_exactly_when_every_expected_document_was_found(
    found_expected: list[tuple[int, int]], verdict: str
) -> None:
    cases = [_case(found / expected if expected else None) for found, expected in found_expected]
    pooled_found = sum(f for f, _ in found_expected)
    pooled_expected = sum(e for _, e in found_expected)
    assert (pooled_found == pooled_expected) == (verdict == "pass")
    assert identifier_verdict({"c": cases}, gate_decoys=True).verdict == verdict
