"""No read receipt and no ledger row holds what a read asked or what it was answered.

A memory whose value holds one marker and a document whose text holds another are read
by `memory.search` with the first marker as its query, `knowledge.search` with the
second, `knowledge.get`, and an `insights.query` whose statement carries a third marker
in a comment. Once each read's receipt and every request's ledger row has landed, every
column of both receipt tables and of both ledger streams, `args` included, is read for
those requests: none holds any marker. A receipt names items, revisions and principals;
a ledger row keeps digests of free text, as the statement's row shows.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.observability.event_args import text_digest
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("receipts-text")
_TABLES = (
    "loom.read_receipts",
    "loom.read_receipts_private",
    "loom.agent_events",
    "loom.agent_events_private",
)


def _rows(ch: Any, table: str, request_ids: list[str]) -> list[dict[str, Any]]:
    """Every column of the table's rows for the requests."""
    return list(
        ch.query(
            f"SELECT * FROM {table} WHERE org = {{org:String}}"
            " AND request_id IN {rids:Array(String)}",
            parameters={"org": ORG, "rids": request_ids},
        ).named_results()
    )


async def test_no_receipt_or_ledger_row_holds_a_query_or_an_answer(
    control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]
) -> None:
    ns = f"rt-{uuid.uuid4().hex[:6]}"
    tag = uuid.uuid4().hex[:10]
    in_memory, in_document, in_statement = f"zqmem{tag}", f"zqdoc{tag}", f"zqsql{tag}"
    statement = f"SELECT 1 /* {in_statement} */"
    uri = f"doc://runbooks/vault-{tag}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"])
    scope = {"org": ORG, "namespace": ns, "agent": "w"}
    rids: dict[str, str] = {}

    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60.0,
    ) as c:

        async def call(op: str, label: str = "", refusal: str = "", **body: Any) -> dict[str, Any]:
            """The op's answer; a 503 with the code `refusal` is accepted too."""
            rid = f"rt-{label or op}-{uuid.uuid4().hex[:12]}"
            r = await c.post(f"/v1/{op}", json={**scope, **body}, headers={"X-Request-Id": rid})
            if label:
                rids[label] = rid
            answer: dict[str, Any] = r.json()
            refused = bool(refusal) and r.status_code == 503
            assert r.status_code == 200 or (refused and answer["detail"]["code"] == refusal), (
                f"{op}: {r.text[:300]}"
            )
            return answer

        await call("memory.set", memory_key="vault", value=f"the vault word is {in_memory}")
        await call("knowledge.add", content=f"the archive word is {in_document}", source_uri=uri)

        async def found() -> bool:
            hits = await call("memory.search", "memory", query=in_memory, top_k=5)
            docs = await call(
                "knowledge.search", "knowledge", query=in_document, namespace_scope="this"
            )
            return bool(hits.get("results")) and bool(docs.get("results"))

        await eventually(found, description="both searches find their item")
        await call("knowledge.get", "get", source_uri=uri)
        # The analyst user runs the statement. Where that user is not ready, always under
        # Loom Lite, the handler refuses the admitted call, whose ledger row still keeps
        # the call's arguments: the scan covers the statement either way.
        await call("insights.query", "insights", refusal="ANALYSIS_UNAVAILABLE", sql=statement)

    reads = [rids["memory"], rids["knowledge"], rids["get"]]
    every = list(rids.values())

    async def landed() -> bool:
        receipts = {r["request_id"] for r in _rows(ch_client, "loom.read_receipts", reads)}
        ledger = {r["request_id"] for r in _rows(ch_client, "loom.agent_events", every)}
        return receipts == set(reads) and ledger == set(every)

    await eventually(landed, description="each read's receipt and every ledger row land")
    # The statement reached its row, as a digest: the scan below reads a row that held it.
    (asked,) = _rows(ch_client, "loom.agent_events", [rids["insights"]])
    assert asked["args"]["sql"] == text_digest(statement)
    for table in _TABLES:
        text = " ".join(str(v) for row in _rows(ch_client, table, every) for v in row.values())
        for marker in (in_memory, in_document, in_statement):
            assert marker not in text, (table, marker)
    assert _rows(ch_client, "loom.read_receipts_private", every) == []
