"""The query's identifiers the literal leg looks up: the planner's ids, then symbols and
file names, lower-cased, each once, at most three, none the text index cannot prune by."""

from __future__ import annotations

import pytest

from server.knowledge.app.literal_terms import MAX_LITERAL_TERMS, literal_terms


@pytest.mark.parametrize(
    ("query", "terms"),
    [
        ("why does x-ab-12 fail in parseConfig", ("x-ab-12", "parseconfig")),
        ("X-AB-12 and x-ab-12 again", ("x-ab-12",)),
        ("how do we deploy on fridays", ()),
    ],
)
def test_the_query_s_identifiers_are_its_terms(query: str, terms: tuple[str, ...]) -> None:
    """Fails when an identifier of the query is missed, kept in its case or twice, or a
    plain word becomes a term."""
    assert literal_terms(query) == terms


def test_at_most_three_terms_run() -> None:
    """Fails when a query naming many identifiers puts more arms in the statement than
    the cap."""
    terms = literal_terms("x-ab-12 y-cd-34 z-ef-56 w-gh-78")
    assert len(terms) == MAX_LITERAL_TERMS == 3
    assert terms == ("x-ab-12", "y-cd-34", "z-ef-56")
