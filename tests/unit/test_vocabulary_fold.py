"""The team vocabulary's comparison space (`vocabulary_fold`): the shared fixture the
coding-agent plugins also read, each singular rule, the two word lists, and the common
word guard."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.identity.domain import vocabulary_fold as fold

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "integrations/claude-code-plugin/tests/fixtures/vocabulary-fold.json"
)
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_the_fixture_is_this_fold_version() -> None:
    assert CASES["fold_version"] == fold.FOLD_VERSION
    assert len(CASES["cases"]) >= 150


@pytest.mark.parametrize("case", CASES["cases"], ids=lambda c: repr(c["text"]))
def test_each_fixture_text_folds_as_written(case: dict[str, object]) -> None:
    assert list(fold.fold_tokens(str(case["text"]))) == case["fold_tokens"]
    assert fold.key_text(str(case["text"])) == case["key_text"]


def test_the_fixture_holds_every_listed_word() -> None:
    texts = {c["text"] for c in CASES["cases"]}
    assert fold.INVARIANT_S <= texts
    assert set(fold.PLURALS) | set(fold.PLURALS.values()) <= texts


@pytest.mark.parametrize(
    ("token", "singular"),
    [
        ("bus", "bus"),  # three characters or fewer
        ("news", "news"),  # INVARIANT_S
        ("caches", "cache"),  # PLURALS
        ("policies", "policy"),  # ies, five characters or more
        ("ties", "tie"),  # ies under five: the s rule
        ("classes", "class"),
        ("statuses", "status"),
        ("indexes", "index"),
        ("batches", "batch"),
        ("hashes", "hash"),
        ("address", "address"),  # ss
        ("corpus", "corpus"),  # us
        ("analysis", "analysis"),  # is
        ("orders", "order"),  # s
        ("order", "order"),
    ],
)
def test_each_singular_rule(token: str, singular: str) -> None:
    assert fold.singular(token) == singular


def test_each_listed_plural_folds_as_its_singular_and_each_invariant_word_stays() -> None:
    for plural, singular in fold.PLURALS.items():
        assert fold.key_text(plural) == fold.key_text(singular) == singular
    for word in fold.INVARIANT_S:
        assert fold.singular(word) == word


def test_a_name_folds_alike_in_every_spelling() -> None:
    spellings = ["sales_orders", "sales orders", "SalesOrder", "Sales-Order", "SALES_ORDERS"]
    assert {fold.key_text(s) for s in spellings} == {"sale_order"}
    assert fold.subtokens("HTTPServer") == ("http", "server")
    assert fold.subtokens("v2Api") == ("v", "2", "api")
    # An acronym's plural folds as the acronym, which the singular rules alone cannot.
    assert fold.key_text("user IDs") == fold.key_text("user_id") == "user_id"
    assert fold.key_text("APIs") == "api"


def test_unicode_case_splits_and_a_caseless_script_does_not() -> None:
    assert len(fold.subtokens("ЗаказКлиента")) == 2
    assert len(fold.subtokens("顧客注文")) == 1
    # NFKC first: full width and a ligature fold as the plain letters.
    assert fold.key_text("Ｃｕｓｔｏｍｅｒｓ") == "customer"
    assert fold.key_text("ﬁles") == "file"
    assert fold.key_text("cafe\u0301") == fold.key_text("caf\u00e9")


def test_every_common_word_is_its_own_singular_and_business_nouns_are_left_off() -> None:
    assert all(fold.singular(w) == w for w in fold.COMMON_WORDS)
    for noun in ("customer", "account", "product", "invoice", "payment", "report"):
        assert noun not in fold.COMMON_WORDS


def test_a_term_named_only_by_common_words_is_guarded() -> None:
    assert fold.code_only(("order",)) and not fold.code_only(("purchase", "order"))
    assert fold.guarded("order", [])
    assert fold.guarded("order", ["request"])
    assert not fold.guarded("order", ["purchase order"])
    assert not fold.guarded("customer", [])
