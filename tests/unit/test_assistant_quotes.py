"""A quote is compared with the text a read returned in a folded form: markup, runs of
whitespace and case do not decide whether the text holds it."""

from __future__ import annotations

import pytest

from server.assistant.domain.quotes import fold, quote_in


def test_fold_removes_markup_keeps_a_link_label_collapses_whitespace_and_casefolds() -> None:
    text = (
        "**Refunds** take <b>five</b>\n\n business days; see [the policy](https://example.com/p)."
    )
    assert fold(text) == "refunds take five business days; see the policy."


def test_fold_reads_compatibility_forms_as_their_plain_letters() -> None:
    assert fold("ﬁnal  SALE") == "final sale"


@pytest.mark.parametrize("quote", ["", "   ", "**", "<b></b>"])
def test_an_empty_quote_is_in_no_text(quote: str) -> None:
    assert not quote_in(quote, "Refunds take five business days.")


@pytest.mark.parametrize(
    "quote",
    [
        "refunds take five business days",
        "Refunds   take\nfive Business days",
        "REFUNDS TAKE **five** business days",
    ],
)
def test_a_quote_that_differs_only_in_whitespace_case_or_markup_is_in(quote: str) -> None:
    assert quote_in(quote, "Policy:\n\nRefunds take five\tbusiness days.")


def test_a_quote_with_a_changed_word_is_not_in() -> None:
    assert not quote_in("Refunds take six business days", "Refunds take five business days.")
