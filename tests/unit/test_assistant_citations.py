"""Citation parsing preserves complete source keys and section names, and a knowledge.grep
line verifies a citation of its document alone."""

from __future__ import annotations

from server.assistant.app import evidence
from server.assistant.app.tools import Receipt
from server.assistant.domain.citations import parse

SQL = "SELECT agent, count() FROM memory GROUP BY agent"
ANSWER = f"""handbook-bot wrote 7 [memory:policy/deploy/freeze@v12], see
[doc:handbook/deploy-runbook.md § Deploy runbook > Canary, revision 3] and
[doc:contracts/hosting.txt] and [code:server/main.py:40], and
[memory:policy/deploy/freeze@v12] again.

```sql
{SQL}
```
"""


def test_every_citation_form_is_parsed_once() -> None:
    cited = parse(ANSWER)
    assert [c.kind for c in cited] == ["memory", "doc", "doc", "code", "sql"]
    memory, runbook, contract, code, sql = cited
    assert memory.key == "policy/deploy/freeze"
    assert runbook.source_uri == "handbook/deploy-runbook.md"
    assert runbook.section == ("Deploy runbook", "Canary")
    assert runbook.revision == "3"
    assert contract.section == () and code.path == "server/main.py"
    assert sql.sql == SQL


def test_a_key_with_an_at_sign_and_a_section_with_a_comma_are_parsed_whole() -> None:
    memory, doc = parse("[memory:user/pref/a@b.com@v3] [doc:spec.pdf § Billing, refunds]")
    assert memory.key == "user/pref/a@b.com"
    assert doc.section == ("Billing, refunds",)


def _grep_receipt(*uris: str) -> Receipt:
    lines = [{"namespace": "team", "source_uri": u, "line": 4, "text": "freeze"} for u in uris]
    result = {"lines": lines, "truncated": False, "scanned_documents": 9}
    return Receipt("knowledge.grep", {"pattern": "freeze"}, result, "model_tool", 1)


def test_a_doc_citation_is_verified_by_a_grep_line_of_its_document() -> None:
    receipts = [_grep_receipt("handbook/deploy-runbook.md", "contracts/hosting.txt")]
    cited = evidence.verify("[doc:handbook/deploy-runbook.md] [doc:handbook/other.md]", receipts)
    assert [c.verified for c in cited] == [True, False]


def test_a_grep_line_does_not_verify_a_citation_that_names_a_section_or_a_revision() -> None:
    receipts = [_grep_receipt("handbook/deploy-runbook.md")]
    cited = evidence.verify(
        "[doc:handbook/deploy-runbook.md § Deploy runbook] "
        "[doc:handbook/deploy-runbook.md, revision 3]",
        receipts,
    )
    assert [c.verified for c in cited] == [False, False]
