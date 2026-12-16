"""Living documents call no model. Reading and checking documents leaves the provider
counters on each call's `loom.agent_events` row (`llm_calls`, `model`, the token counts)
at zero; a document write that anchors its sections, the `code_doc_anchors` follow pass
that marks one, and the reads of the document ask the model provider for nothing
(`anchored_repo` records and refuses every completion), and so do those of the curator's
document-check report, which runs in process. Hidden text is detected, carried, served,
reviewed and rechecked with no model either.

The anchoring case runs its handlers in-process; it skips without LOOM_CH_HOST (house
rule).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.knowledge.domain.check_rules import CODES
from tests.integration import _in_process
from tests.integration._anchored_repo import Anchored, anchored_repo
from tests.integration._eventually import registry_change_adopted, wait_until
from tests.integration._resources import past_rate_limit_sync, unique_org

ORG = unique_org("knomodel")
BILLING = "src/billing.py"
CHARGE = "def charge(card, amount):\n    return amount + 1\n"
TEXT = "# Guide\n\n## Billing\n\n<!-- loom:covers src/billing.py#charge -->\n\nCall `charge`.\n"
# a section long enough for the near-duplicate rule to compare (400 characters or more)
_SECTION = (
    "Rotate the signing key every quarter, publish the new public key a day before it signs "
    "anything, and keep the old key verifying for one more day after the switch. "
) * 3


@pytest.fixture
def repository() -> Iterator[tuple[str, str]]:
    """(org, repo id) of a repository of a fresh org, registered at an indexed head with no
    file once every server process has read the registry again; its row is deleted
    afterwards."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client

    tag = uuid.uuid4().hex[:8]
    org, code_ns, name = unique_org("docs-no-model"), f"code-no-model-{tag}", f"acme/no-model-{tag}"

    async def register() -> None:
        await repo_registry.insert_entry(
            org=org,
            namespace=code_ns,
            repo=name,
            branch="main",
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[],
            exclude=[],
            created_by="no-model-suite",
        )
        await CodeRepo().set_state(org, code_ns, "git_head", "c" * 40)

    async def unregister() -> None:
        await get_client().execute(
            "DELETE FROM loom.code_repos WHERE org = {org:String}", params={"org": org}
        )

    _in_process.run(register)
    registry_change_adopted(time.monotonic())
    yield org, repo_tag(repo_registry.remote_for(name)).removeprefix("repo:")
    _in_process.run(unregister)


def _poster(url: str, token: str, org: str, ns: str) -> Any:
    def post(op: str, **body: Any) -> httpx.Response:
        payload = {"org": org, "namespace": ns, **body}
        r = past_rate_limit_sync(
            lambda: httpx.post(
                f"{url}/v1/{op}",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
                timeout=60,
            )
        )
        assert r.status_code == 200, f"{op}: {r.text[:400]}"
        return r

    return post


def test_document_reads_and_the_file_hook_call_no_model(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, repository: tuple[str, str]
) -> None:
    """A folder listing, a line range, a grep, a coverage lookup, a file read with its
    documents, the stale list (by time and by `stale_since`), a `mine` list, an inspection
    running every document-check code, the near-duplicate finding alone and a checkout's
    texts checked each record a request row with no model, no completion and no embedded
    or generated token. Fails when one of them reaches an LLM or an embedder."""
    org, rid = repository
    ns = f"kb-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="no-model")
    post = _poster(control_plane_url, token, org, ns)
    post("knowledge.add", source_uri="docs/adr/0001.md", content="# ADR\nKeep the token.\n")
    calls: dict[str, tuple[str, dict[str, Any]]] = {
        "folder": ("knowledge.list", {"uri_prefix": ["docs/"], "delimiter": "/"}),
        "lines": (
            "knowledge.get",
            {"source_uri": "docs/adr/0001.md", "lines": {"start": 1, "end": 2}},
        ),
        "grep": ("knowledge.grep", {"pattern": "token", "mode": "regex", "ignore_case": True}),
        "covering": ("knowledge.covering", {"repo": rid, "path": "src/a.py"}),
        "file": (
            "memory.for_file",
            {"path": "src/a.py", "include_documents": True, "tags": [f"repo:{rid}"]},
        ),
        "stale": ("knowledge.list", {"stale": True}),
        "stale_since": ("knowledge.list", {"stale": True, "order": "stale_since"}),
        "mine": ("knowledge.list", {"mine": True}),
        "inspect": ("knowledge.inspect", {}),
        "near_duplicates": ("knowledge.inspect", {"finding": "near_duplicate_sections"}),
        "check_texts": (
            "knowledge.inspect",
            {
                "check_texts": [
                    {
                        "repo": rid,
                        "repo_path": "docs/keys.md",
                        "content": "---\nloom-code: src/keys.py\n---\n# Keys\nSee [ADR](adr/1.md).\n",
                    }
                ]
            },
        ),
    }
    reads = {name: post(op, **body) for name, (op, body) in calls.items()}
    assert reads["grep"].json()["lines"], reads["grep"].text
    assert reads["covering"].json()["code_namespace"], reads["covering"].text
    # the documents leg ran: it answered the repository's documents notice, or its deadline
    # cut it (a leg that failed is noted with its error instead)
    hook = reads["file"].json()
    cut = "memory.for_file: documents_dropped (TimeoutError)" in hook.get("degraded", [])
    assert "repository_documents" in hook or cut, hook
    findings = {f["code"] for f in reads["inspect"].json()["findings"]}
    assert set(CODES) <= findings, reads["inspect"].text[:400]
    assert len(reads["check_texts"].json()["check_results"]) == 1, reads["check_texts"].text
    by_request = {r.headers["X-Request-Id"]: name for name, r in reads.items()}

    def recorded() -> dict[str, tuple] | None:
        rows = ch_client.query(
            "SELECT request_id, operation, model, llm_calls, input_tokens, output_tokens,"
            " embedding_tokens FROM loom.agent_events WHERE org = {org:String}"
            " AND namespace = {ns:String} AND request_id IN {rids:Array(String)}",
            parameters={"org": org, "ns": ns, "rids": list(by_request)},
        ).result_rows
        return (
            {by_request[row[0]]: tuple(row[1:]) for row in rows}
            if len(rows) == len(reads)
            else None
        )

    spent = wait_until(recorded, description="the event rows of the reads")
    assert spent == {name: (op, "", 0, 0, 0, 0) for name, (op, _) in calls.items()}, spent


@pytest.mark.asyncio
async def test_the_curators_document_check_report_calls_no_model(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """The curator pass's four reports, run in process as the pass runs them over a
    namespace holding two documents with the same section, count the near duplicate under
    the `knowledge` source and spend no model call and no embedded token. Fails when a
    report reaches an LLM or an embedder (the near-duplicate rule compares the stored
    vectors)."""
    from server.core.ch import get_client
    from server.memory.app import finding_counts
    from server.observability import cost_accumulator

    org = unique_org("docs-no-model")
    ns = f"kb-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="no-model")
    post = _poster(control_plane_url, token, org, ns)
    for uri in ("docs/keys.md", "docs/keys-copy.md"):
        post("knowledge.add", source_uri=uri, content=f"# Keys\n\n## Rotation\n\n{_SECTION}\n")

    ch = get_client()
    await ch.connect()
    try:
        with cost_accumulator.isolated_op() as spent:
            counted = await finding_counts.reports(org, ns)
    finally:
        await ch.disconnect()
    assert not [k for k in counted.rules_skipped if k.startswith("knowledge")], counted
    assert counted.counts["knowledge.near_duplicate_sections"] >= 1, counted.counts
    assert (spent.llm_calls, spent.embed_tokens, spent.llm_input_tokens) == (0, 0, 0)


@pytest.fixture
async def anchored(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Anchored]:
    async with anchored_repo(ORG, tmp_path, monkeypatch, {BILLING: CHARGE}) as env:
        yield env


@pytest.mark.asyncio
async def test_writes_passes_and_reads_make_no_model_call(anchored: Anchored) -> None:
    from server.knowledge.api.models_knowledge import (
        KnowledgeGetInput,
        KnowledgeListInput,
        KnowledgeOutlineInput,
    )
    from server.knowledge.app.document_reads import (
        handle_knowledge_get,
        handle_knowledge_list,
        handle_knowledge_outline,
    )

    await anchored.write(TEXT)
    await anchored.follow()
    await anchored.commit({BILLING: CHARGE.replace("+ 1", "+ 2")})
    await anchored.follow()
    assert set(await anchored.marks()) == {"Billing"}
    await anchored.write(TEXT.replace("Call `charge`.", "Call `charge`; it adds two."))
    ns, uri = anchored.ns, anchored.uri
    with anchored.writer():
        await handle_knowledge_outline(KnowledgeOutlineInput(org=ORG, namespace=ns, source_uri=uri))
        await handle_knowledge_get(KnowledgeGetInput(org=ORG, namespace=ns, source_uri=uri))
        listed = await handle_knowledge_list(KnowledgeListInput(org=ORG, namespace=ns))
    assert [d.source_uri for d in listed.rows] == [uri]
    assert anchored.model_calls == []


@pytest.mark.usefixtures("ch_target_required", "reference_extractor")
async def test_hidden_text_ingest_and_reads_call_no_model(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Detecting hidden text and carrying it to the document, its chunks and its reads
    calls no LLM (FR-78): the ingest job runs in this process with every LLM client
    refused, and each read that leaves the passages out, or serves them to a person,
    records a request row with no model and no token."""
    from server.llm import client as llm_client
    from tests.integration._hidden_docx import RUN, ingest

    def refused(*_: Any, **__: Any) -> Any:
        raise AssertionError("hidden-text ingest asked for an LLM client")

    llm_client.reset()
    monkeypatch.setattr(llm_client, "_build_llm_client", refused)
    org, ns = unique_org("hidden-no-model"), f"kb-{uuid.uuid4().hex[:8]}"
    agent = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="no-model")
    person = mint_test_token(
        org=org, namespaces=[ns], roles=["writer"], subject="ana", is_service_account=False
    )
    uri = "policies/refunds.docx"
    lexical = {"query": "zanzibar refund", "search_mode": "lexical", "namespace_scope": "this"}
    calls = [
        (agent, "knowledge.get", {"source_uri": uri}),
        (agent, "knowledge.outline", {"source_uri": uri}),
        (agent, "knowledge.grep", {"pattern": "refund", "ignore_case": True}),
        (agent, "knowledge.search", lexical),
        (person, "knowledge.get", {"source_uri": uri, "include_hidden": True}),
        (person, "knowledge.search", {**lexical, "include_hidden": True}),
    ]
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await ingest(c, org, ns, uri, agent)
        answers = []
        for token, op, body in calls:
            r = await c.post(
                f"/v1/{op}",
                json={"org": org, "namespace": ns, **body},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200, f"{op}: {r.text[:400]}"
            answers.append(r)
    # The person's two reads serve the run, so the reads ran over the hidden passages.
    assert all(RUN in a.text for a in answers[-2:]), [a.text[:300] for a in answers[-2:]]
    spent = _spent(ch_client, org, ns, answers)
    assert spent == [("", 0, 0, 0, 0)] * len(answers), spent


@pytest.mark.usefixtures("ch_target_required", "reference_extractor")
async def test_hidden_text_review_and_recheck_call_no_model(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's read of the hidden passages, their choice of one for agents, the filter
    by hidden text and a recheck's request each record a row with no model and no token,
    and the recheck job reaches no embedder: it copies the chunks with new flags. Fails
    when one of them reaches an LLM or an embedder."""
    from server import embedding
    from tests.integration._hidden_docx import WHITE, ingest, run_job
    from tests.integration.test_hidden_text_live import _passage

    org, ns = unique_org("hidden-no-model"), f"kb-{uuid.uuid4().hex[:8]}"
    person = mint_test_token(
        org=org, namespaces=[ns], roles=["writer"], subject="ana", is_service_account=False
    )
    uri = "policies/refunds.docx"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await ingest(c, org, ns, uri, person)
        white = await _passage(c, org, ns, uri, person, WHITE)
        calls = {
            "knowledge.get": {"source_uri": uri, "include_hidden": True},
            "knowledge.update_metadata": {"source_uri": uri, "hidden_visible": [white]},
            "knowledge.list": {"holds_hidden_text": True},
            "knowledge.ingest": {"source_uri": uri, "recheck_hidden": True},
        }
        answers = {}
        for op, body in calls.items():
            r = await c.post(
                f"/v1/{op}",
                json={"org": org, "namespace": ns, **body},
                headers={"Authorization": f"Bearer {person}"},
            )
            assert r.status_code == 200, f"{op}: {r.text[:400]}"
            answers[op] = r
    assert answers["knowledge.update_metadata"].json()["hidden_visible"] == [white]

    def no_embedder() -> Any:
        raise AssertionError("the recheck reached the embedder")

    monkeypatch.setattr(embedding, "get_embedder", no_embedder)
    job = str(answers["knowledge.ingest"].json()["ingestion_id"])
    assert await run_job(org, ns, job) == "ready"
    spent = _spent(ch_client, org, ns, list(answers.values()))
    assert spent == [("", 0, 0, 0, 0)] * len(answers), spent


def _spent(ch_client: Any, org: str, ns: str, answers: list[httpx.Response]) -> list[tuple]:
    """The model and provider counters of each answer's request row, once every row is in."""
    rids = [a.headers["X-Request-Id"] for a in answers]

    def recorded() -> list[tuple] | None:
        rows = ch_client.query(
            "SELECT model, llm_calls, input_tokens, output_tokens, embedding_tokens"
            " FROM loom.agent_events WHERE org = {org:String} AND namespace = {ns:String}"
            " AND request_id IN {rids:Array(String)}",
            parameters={"org": org, "ns": ns, "rids": rids},
        ).result_rows
        return [tuple(row) for row in rows] if len(rows) == len(rids) else None

    return wait_until(recorded, description="the event rows of the hidden-text calls")
