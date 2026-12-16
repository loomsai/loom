"""Reviewed locators and ambiguity at the answer-context boundary."""

import json

import pytest

from bench import glossary_retrieval
from bench.glossary_retrieval import (
    BUDGET,
    DOCS,
    GLOSSARY,
    LINKS,
    USAGE,
    measure,
    retrieve,
    unlink_source,
)

SCOPE = {"org": "fixture", "namespace": "reporting"}


def passage(uri, chunk, text):
    return dict(
        namespace="reporting",
        source_uri=uri,
        revision=1,
        chunk_idx=chunk,
        content=text,
        lexical_score=1.0,
    )


def run_query(entries, searches, query="What counts as AA?", enabled=True):
    def call(op, **body):
        assert all(body[k] == v for k, v in SCOPE.items())
        if op == "knowledge.get":
            assert enabled and body["source_uri"] == GLOSSARY
            return {"found": True, "revision": 3, "content": json.dumps(entries)}
        assert op == "knowledge.search" and body["namespace_scope"] == "this"
        return {"results": searches.get(body["uri_prefix"][0], [])}

    return retrieve(call, SCOPE, query, enabled)


def test_only_reviewed_chunk_is_definition_evidence():
    uri = "reports/usage"
    mention = passage(uri, 0, "See Engaged workspace in Definitions.")
    definition = passage(uri, 1, "Engaged workspace means an export this week.")
    entries = [["AA", "Engaged workspace", uri, 1, 1]]
    searches = {"reports/": [mention], uri: [mention, definition]}
    result = run_query(entries, searches)
    assert [(h["chunk"], h["glossary_revision"]) for h in result.citations] == [(1, 3), (0, None)]
    assert not result.clarification
    assert run_query(entries, searches, "AAA") == run_query(entries, searches, enabled=False)


def test_alias_search_recovers_a_definition_only_the_canonical_term_finds():
    question = "Which accounts qualify for AA?"
    term = "Enabled identity"
    uri = "reports/accounts"
    mention = passage(uri, 0, "For AA, see the definitions in this report.")
    definition = passage(uri, 1, "Enabled identity counts people who can log in.")

    def call(op, **body):
        if op == "knowledge.get":
            return {"found": True, "revision": 3, "content": json.dumps([["AA", term, uri, 1, 1]])}
        return {"results": [definition] if body["query"] == term else [mention]}

    assert retrieve(call, SCOPE, question, False).citations[0]["text"] == mention["content"]
    result = retrieve(call, SCOPE, question, True)
    assert [(hit["text"], hit["glossary_revision"]) for hit in result.citations] == [
        (definition["content"], 3),
        (mention["content"], None),
    ]


@pytest.mark.parametrize("cause", ["depth", "characters"])
def test_incomplete_ambiguous_context_requests_clarification(cause):
    terms = ["Enabled identity", "Paying customer", "Engaged workspace"]
    if cause == "characters":
        terms.pop()
    entries = [["AA", term, f"reports/{idx}", 1, 0] for idx, term in enumerate(terms)]
    searches = {uri: [passage(uri, chunk, term)] for _, term, uri, _, chunk in entries}
    if cause == "characters":
        searches["reports/1"][0]["content"] += "x" * BUDGET
    outcome = run_query(entries, searches)
    assert outcome.clarification and outcome.citations == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("revision", 2),
        ("source_uri", "reports/usage-archive"),
        ("namespace", "other"),
        ("content", "Heading removed"),
        ("chunk_idx", 1),
    ],
)
def test_mismatched_target_cannot_ground_a_definition(field, value):
    uri = "reports/usage"
    hit = passage(uri, 0, "Engaged workspace")
    hit[field] = value
    outcome = run_query([["AA", "Engaged workspace", uri, 1, 0]], {uri: [hit]})
    assert not outcome.citations


def test_one_verified_alternative_cannot_settle_an_ambiguous_alias():
    uri = "reports/usage"
    entries = [["AA", "Engaged workspace", uri, 1, 0], ["AA", "Customer", "reports/other", 1, 0]]
    result = run_query(entries, {uri: [passage(uri, 0, "Engaged workspace")]})
    assert result.clarification and not result.citations
    assert "reports/other" not in result.clarification


def test_retiring_a_source_removes_all_its_aliases_once():
    target = ["AA", "Engaged workspace", "reports/usage", 1, 0]
    keep = ["AA", "Customer", "reports/billing", 1, 0]
    content = json.dumps([target, ["BB", *target[1:]], keep])
    writes = []

    def curator(op, **body):
        nonlocal content
        assert body["source_uri"] == GLOSSARY
        if op == "knowledge.get":
            return {"found": True, "content": content}
        assert op == "knowledge.upsert"
        content = body["content"]
        writes.append(json.loads(content))

    unlink_source(curator, SCOPE, "reports/usage")
    unlink_source(curator, SCOPE, "reports/usage")
    assert writes == [[keep]]


def test_measure_keeps_zero_hit_glossary_arm():
    def no_hits(op, **body):
        if op == "knowledge.get":
            return {
                "found": True,
                "revision": 1,
                "content": json.dumps([["AA", "Engaged workspace", USAGE, 1, 0]]),
            }
        return {"results": []}

    rows = []
    measure(
        no_hits,
        SCOPE,
        rows,
        "miss",
        "AA",
        [USAGE],
        [("AA", "Engaged workspace", USAGE, 1, 0)],
        1,
        1,
    )
    assert [row["enabled"] for row in rows] == [False, True]
    for row in rows:
        assert row["ms"] >= 0 and not row["all_required"]
        assert row["citations"] == [] and row["wrong_sources"] == 0


def test_measure_keeps_clarification_in_pair():
    def partial(op, **body):
        if op == "knowledge.get":
            return {"found": True, "revision": 1, "content": json.dumps(LINKS)}
        return {"results": []}

    rows = []
    measure(partial, SCOPE, rows, "ambiguous", "AA", [LINKS[1][2], LINKS[2][2]], LINKS, 1, 1)
    assert len(rows) == 2
    assert rows[1]["enabled"] and rows[1]["clarification"]
    assert rows[1]["ms"] >= 0 and not rows[1]["all_required"]


def test_identical_text_in_another_chunk_is_wrong_evidence(monkeypatch):
    citation = dict(
        namespace="reporting",
        uri=USAGE,
        revision=1,
        chunk=1,
        text=DOCS[USAGE],
        glossary_revision=None,
    )
    monkeypatch.setattr(
        glossary_retrieval, "retrieve", lambda *args: glossary_retrieval.Context([citation.copy()])
    )
    rows = []
    measure(None, SCOPE, rows, "duplicate", "QZA", [USAGE], LINKS, 1, 1)
    assert len(rows) == 2
    assert all(not row["all_required"] and row["wrong_sources"] == 1 for row in rows)

    # A bad reviewed marker is an instrument error; an ordinary wrong hit was scored above.
    def wrongly_marked(reader, scope, query, enabled):
        return glossary_retrieval.Context(
            [dict(citation, glossary_revision=1 if enabled else None)]
        )

    monkeypatch.setattr(glossary_retrieval, "retrieve", wrongly_marked)
    with pytest.raises(ValueError, match="marked outside"):
        measure(None, SCOPE, [], "bad marker", "QZA", [USAGE], LINKS, 1, 1)


@pytest.mark.parametrize("glossary_revision", [None, 1])
def test_out_of_scope_citation_fails_measurement(monkeypatch, glossary_revision):
    citation = dict(
        namespace="finance",
        uri=USAGE,
        revision=1,
        chunk=0,
        text=DOCS[USAGE],
        glossary_revision=glossary_revision,
    )
    monkeypatch.setattr(
        glossary_retrieval, "retrieve", lambda *args: glossary_retrieval.Context([citation])
    )
    with pytest.raises(ValueError, match="outside the requested namespace"):
        measure(None, SCOPE, [], "scope", "QZA", [USAGE], LINKS, 1, 1)
