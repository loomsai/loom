"""A verified citation carries the display and evidence fields of the item of the read it
matched, copied from that item alone: a document read that carried no title, link or date
is completed from its live row in one read per answer, inside the answer's namespace. An
unverified citation carries none of them."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.assistant.api.models import AssistantAskOutput, AssistantCitation
from server.assistant.app import citation_rows, evidence
from server.assistant.app.tools import Receipt
from server.assistant.domain.citation_fields import (
    CITATION_TAGS_MAX,
    SNIPPET_CHARS,
    display_date,
)
from server.knowledge.app import hit_documents
from server.observability import degradations
from tests.unit._assistant_script import Turn, run_answer

HOME = "acme-handbook"
MODIFIED, CREATED, SYNCED = (
    "2026-03-02T09:30:00+00:00",
    "2025-11-20T14:00:00+00:00",
    "2026-03-04T06:00:00+00:00",
)
LOCATOR = {"page": 3, "authors": [{"name": "Handbook Editor"}], "authors_total": 1}
HIT = {
    "source_uri": "handbook/deploys.md",
    "chunk_idx": 2,
    "content": "Deploys freeze from Friday noon until Monday morning.",
    "tags": ["deploys", "policy"],
    "namespace": "",
    "section": "Deploys > Freeze",
    "title": "Deploy handbook",
    "source_link": "https://wiki.example.com/handbook/deploys",
    "source_modified_at": MODIFIED,
    "created_at": CREATED,
    "authority": "authoritative",
    "evidence": "discovery",
    "matched_by": ["words"],
    "locator": LOCATOR,
    "synced_from": {"name": "team-wiki", "kind": "wiki", "document_id": "p-1", "synced_at": SYNCED},
    "use_guidance": {"lifecycle": {"status": "current"}},
}
CITED = "[doc:handbook/deploys.md § Deploys > Freeze]"
EVERY_FIELD = {
    "title": "Deploy handbook",
    "link": "https://wiki.example.com/handbook/deploys",
    "date": MODIFIED,
    "date_kind": "modified",
    "modified_at": MODIFIED,
    "created_at": CREATED,
    "synced_at": SYNCED,
    "status": "current",
    "authority": "authoritative",
    "complete": False,
    "origin": LOCATOR,
    "namespace": HOME,
    "source": "team-wiki",
    "source_kind": "wiki",
    "tags": ["deploys", "policy"],
    "snippet": "Deploys freeze from Friday noon until Monday morning.",
    "sql_digest": "",
}
# Every field a verified citation may carry beyond the check itself, as an unread one has it.
EMPTY = {
    name: field.get_default(call_default_factory=True)
    for name, field in AssistantCitation.model_fields.items()
    if name not in {"kind", "text", "verified", "reason", "ref", "anchor"}
}


def _receipt(op: str, result: dict[str, Any], **arguments: Any) -> Receipt:
    return Receipt(op, {"org": "acme", "namespace": HOME, **arguments}, result, "model_tool", 1)


def _search(*hits: dict[str, Any]) -> Receipt:
    return _receipt("knowledge.search", {"results": list(hits)}, query="deploy freeze")


def _grep(*lines: tuple[str, str]) -> Receipt:
    rows = [{"namespace": ns, "source_uri": uri, "line": 4, "text": "freeze"} for ns, uri in lines]
    return _receipt("knowledge.grep", {"lines": rows, "truncated": False}, pattern="freeze")


def _row(uri: str, namespace: str = HOME, **fields: Any) -> dict[str, Any]:
    """A live document row as `hit_documents.page_rows` answers it."""
    metadata = {"source_created_at": CREATED, "source_modified_at": MODIFIED}
    return {
        "namespace": namespace,
        "source_uri": uri,
        "title": f"Title of {uri}",
        "source_link": f"https://wiki.example.com/{uri}",
        "source_modified_at": MODIFIED,
        "metadata": json.dumps(metadata),
        "tags": ["handbook"],
        **fields,
    }


class Reads:
    """The row read the citations' completion makes, recorded and answered as set."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.failure: Exception | None = None
        self.row_reads: list[list[tuple[str, str]]] = []

    async def page_rows(self, org: str, keys: list[tuple[str, str]]) -> list[dict[str, Any]]:
        assert org == "acme"
        self.row_reads.append(list(keys))
        if self.failure:
            raise self.failure
        return [r for r in self.rows if (r["namespace"], r["source_uri"]) in keys]


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
    reads = Reads()
    monkeypatch.setattr(hit_documents, "page_rows", reads.page_rows)
    return reads


def _checked(text: str, receipts: list[Receipt]) -> tuple[list[AssistantCitation], list[str]]:
    """The citations of `text` as an answer ends them: verified against `receipts`, then
    completed; and the degradations the completion noted."""

    async def run() -> tuple[list[AssistantCitation], list[str]]:
        cited = evidence.verify(text, receipts)
        await citation_rows.fill("acme", HOME, cited)
        return cited, degradations.current()

    return asyncio.run(run())


def _shown(citation: AssistantCitation) -> dict[str, Any]:
    return {k: v for k, v in citation.model_dump().items() if k in EMPTY}


def test_a_search_hit_fills_every_field_of_its_citation(reads: Reads) -> None:
    (cited,), _ = _checked(CITED, [_search(HIT)])
    assert cited.verified and _shown(cited) == EVERY_FIELD
    assert reads.row_reads == []


def test_the_stream_the_whole_answer_and_the_op_carry_the_same_citation(
    monkeypatch: pytest.MonkeyPatch, reads: Reads
) -> None:
    def tools_answer(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        return {"results": [HIT] if name == "loom_knowledge_search" else []}

    def answered(*, live: bool) -> tuple[Any, list[Any]]:
        text = f"Deploys freeze on Fridays {CITED}."
        return run_answer(
            monkeypatch,
            "When do deploys freeze?",
            turns=[Turn(text)],
            tools_answer=tools_answer,
            live=live,
        )

    _, events = answered(live=True)
    (streamed,) = next(
        e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations"
    )["citations"]
    whole, _ = answered(live=False)
    output = AssistantAskOutput(citations=whole.citations).model_dump(mode="json")
    assert output["citations"] == [streamed] == [c.model_dump() for c in whole.citations]
    assert streamed["verified"] and {k: streamed[k] for k in EVERY_FIELD} == EVERY_FIELD


def test_a_document_with_no_link_cites_an_empty_one_and_still_supports_the_answer(
    reads: Reads,
) -> None:
    reads.rows = [_row("handbook/oncall.md", source_link="", title="")]
    hit = {**HIT, "source_link": None}
    text = f"Deploys freeze on Fridays {CITED}; the rota is posted [doc:handbook/oncall.md]."
    receipts = [_search(hit), _grep((HOME, "handbook/oncall.md"))]
    cited, _ = _checked(text, receipts)
    assert [(c.verified, c.link) for c in cited] == [(True, ""), (True, "")]
    assert evidence.support(text, receipts, cited) == "supported"


def test_a_copy_names_the_source_that_wrote_it_and_when_that_source_confirmed_it(
    reads: Reads,
) -> None:
    (cited,), _ = _checked(CITED, [_search(HIT)])
    assert (cited.source, cited.source_kind, cited.synced_at) == ("team-wiki", "wiki", SYNCED)


def test_grep_citations_of_two_documents_read_their_rows_once(reads: Reads) -> None:
    deploys, oncall = "handbook/deploys.md", "handbook/oncall.md"
    reads.rows = [_row(deploys), _row(oncall)]
    text = f"See [doc:{deploys}], [doc:{oncall}] and again [doc: {deploys}]."
    cited, _ = _checked(text, [_grep((HOME, deploys), (HOME, oncall))])
    assert reads.row_reads == [[(HOME, deploys), (HOME, oncall)]]
    assert [c.verified for c in cited] == [True, True, True]
    for c, uri in zip(cited, [deploys, oncall, deploys], strict=True):
        assert (c.title, c.link) == (f"Title of {uri}", f"https://wiki.example.com/{uri}")
        assert (c.modified_at, c.created_at, c.tags) == (MODIFIED, CREATED, ["handbook"])
        assert (c.date, c.date_kind) == (MODIFIED, "modified")
        assert (c.snippet, c.namespace) == ("freeze", HOME)


def test_a_read_that_carried_a_title_reads_no_row(reads: Reads) -> None:
    got = {"found": True, "source_uri": "handbook/deploys.md", "title": "Deploy handbook"}
    (cited,), _ = _checked("[doc:handbook/deploys.md]", [_receipt("knowledge.get", got)])
    assert cited.verified and cited.title == "Deploy handbook"
    assert reads.row_reads == []


def test_an_unreadable_row_leaves_the_fields_empty_and_the_citation_verified(
    reads: Reads,
) -> None:
    reads.failure = ConnectionError("no route to the store")
    (cited,), noted = _checked("[doc:handbook/oncall.md]", [_grep((HOME, "handbook/oncall.md"))])
    assert cited.verified and (cited.title, cited.link, cited.date) == ("", "", "")
    assert noted == ["assistant: citation_rows_unread (ConnectionError)"]


def test_the_date_shown_is_the_modified_one_else_the_created_one(reads: Reads) -> None:
    assert display_date(MODIFIED, CREATED) == (MODIFIED, "modified")
    assert display_date("", CREATED) == (CREATED, "created")
    assert display_date("", "") == ("", "")
    (cited,), _ = _checked(CITED, [_search({**HIT, "source_modified_at": None})])
    assert (cited.date, cited.date_kind) == (CREATED, "created")


def test_a_live_row_with_only_a_created_date_shows_it(reads: Reads) -> None:
    reads.rows = [_row("handbook/oncall.md", source_modified_at=None)]
    (cited,), _ = _checked("[doc:handbook/oncall.md]", [_grep((HOME, "handbook/oncall.md"))])
    assert (cited.modified_at, cited.date, cited.date_kind) == ("", CREATED, "created")


def test_tags_and_the_snippet_are_cut_to_their_bounds(reads: Reads) -> None:
    hit = {**HIT, "tags": [f"tag-{i}" for i in range(25)], "content": "x" * 5000}
    (cited,), _ = _checked(CITED, [_search(hit)])
    assert cited.tags == [f"tag-{i}" for i in range(CITATION_TAGS_MAX)]
    assert len(cited.snippet) == SNIPPET_CHARS == 200


def test_a_statement_citation_carries_its_digest(reads: Reads) -> None:
    sql = "SELECT count() FROM memory"
    receipt = _receipt("insights.query", {"rows": [[3]], "sql_digest": "sha256:aa"}, sql=sql)
    (cited,), _ = _checked(f"```sql\n{sql}\n```", [receipt])
    assert cited.verified and cited.sql_digest == "sha256:aa"


def test_a_row_outside_the_answer_namespace_is_never_read(reads: Reads) -> None:
    reads.rows = [_row("handbook/oncall.md", namespace="other")]
    (cited,), _ = _checked("[doc:handbook/oncall.md]", [_grep(("other", "handbook/oncall.md"))])
    assert cited.verified and cited.namespace == "other" and cited.title == ""
    assert reads.row_reads == []


def test_an_unverified_citation_carries_no_field_even_beside_a_verified_one_of_its_document(
    reads: Reads,
) -> None:
    reads.rows = [_row("handbook/oncall.md")]
    text = "[doc:handbook/oncall.md § Missing] [doc:handbook/oncall.md]"
    unread, read = _checked(text, [_grep((HOME, "handbook/oncall.md"))])[0]
    assert not unread.verified and _shown(unread) == EMPTY
    assert read.verified and read.title == "Title of handbook/oncall.md"


def test_a_memory_citation_has_no_title_or_link(reads: Reads) -> None:
    rows = [{"value": "Deploys freeze on Fridays.", "version": 3, "tags": ["policy"]}]
    receipt = _receipt("memory.history", {"rows": rows}, memory_key="policy/deploys")
    (cited,), _ = _checked("[memory:policy/deploys@v3]", [receipt])
    assert cited.verified and (cited.title, cited.link) == ("", "")
    assert (cited.snippet, cited.tags, cited.namespace) == (
        "Deploys freeze on Fridays.",
        ["policy"],
        HOME,
    )
    assert reads.row_reads == []


def test_a_help_citation_carries_no_item_field(reads: Reads) -> None:
    result = {"found": True, "path": "guides/tokens.md", "text": "Mint a token.", "title": "Tokens"}
    (cited,), _ = _checked("[help:docs/guides/tokens.md]", [_receipt("help.get", result)])
    assert cited.verified and _shown(cited) == EMPTY
