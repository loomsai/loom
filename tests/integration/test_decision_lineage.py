"""Lineage edges of mined decisions on the real schema: each decision the extractor mines
from a document gets one `live` edge naming its row, the document's revision and the
quotes it was mined from; a decision an older build mined gets its edge from the lineage
worker's backfill; a pinned decision whose document is gone keeps a `kept` edge and reads
"source gone" (`use_guidance.freshness.source` `missing`, a worklist `evidence_changed`
item with state `source_gone`); a namespace erasure stamps the edges of other namespaces'
decisions quoting its documents, and a user erasure the edges quoting the user's
documents, `cause = 'erasure'` and no quote, so the census passes.

Documents, decisions, the backfill and the erasures run in-process; the reads a client
makes go to the server. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.memory.domain.lineage import EXTRACTOR_AGENT, quote_sha256
from tests.integration import _lineage as lineage
from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

URI = "design/storage.md"
PAGE_OUTCOME = "Readers fetch one page of rows at a time."
OUTCOMES = {PAGE_OUTCOME, "Writes retry three times with backoff."}
PAGE_READS = "Page reads"


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("lineage")


def _caller(base: str, token: str, org: str) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = httpx.post(
            f"{base}/v1/{op}",
            json={"org": org, **body},
            headers={"Authorization": f"Bearer {token}"},
            timeout=120,
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text}"
        out: dict[str, Any] = r.json()
        return out

    return call


async def test_each_mined_decision_gets_one_live_edge(org: str) -> None:
    """Fails when a mined decision has no edge, or one whose row, document, revision,
    section, origin, quotes or judged version is not what the run wrote, or when a run
    that finds the document unchanged writes the edges again."""
    ns = "decisions"
    revision = await lineage.add(org, ns, URI)
    keys = await lineage.mine(org, ns, URI)
    assert len(keys) == 2
    rows = await lineage.rows(org, ns)
    got = await lineage.edges(org, namespace=ns)
    assert sorted(e["memory_key"] for e in got) == sorted(keys)
    outcomes = set()
    for e in got:
        row = rows[e["memory_key"]]
        quotes = json.loads(e["quotes"])
        outcomes.add(quotes[0]["text"])
        assert len(quotes) == 2
        # A document has no turns; each quote keeps where it stands in the text.
        assert all(
            {k: q[k] for k in ("turn_id", "speaker", "said_at", "permalink", "recording_file")}
            == {
                "turn_id": None,
                "speaker": "",
                "said_at": None,
                "permalink": "",
                "recording_file": 0,
            }
            and lineage.DOC[q["char_start"] : q["char_end"]] == q["text"]
            for q in quotes
        ), quotes
        assert {k: e[k] for k in _FIELDS} == {
            "agent": EXTRACTOR_AGENT,
            "user_id": "-",
            "session_id": "-",
            "doc_namespace": ns,
            "source_uri": URI,
            "memory_id": row["memory_id"],
            "source_name": "",
            "doc_user_id": "-",
            "section": row["source_resource_id"].removeprefix(f"knowledge:{ns}/{URI}#"),
            "doc_revision": revision,
            "origin": "document",
            "item_type": "other_document",
            "item_time": None,
            "outcome_quote_sha256": quote_sha256(quotes[0]["text"]),
            "check_flags": "[]",
            "state": "live",
            "cause": "",
            "kept_by": "",
            "pass_id": "",
            "judged_version": row["version"],
        }
    assert outcomes == OUTCOMES

    versions = [e["version"] for e in got]
    assert await lineage.mine(org, ns, URI) == []
    assert [e["version"] for e in await lineage.edges(org, namespace=ns)] == versions


_FIELDS = (
    "agent",
    "user_id",
    "session_id",
    "doc_namespace",
    "source_uri",
    "memory_id",
    "source_name",
    "doc_user_id",
    "section",
    "doc_revision",
    "origin",
    "item_type",
    "item_time",
    "outcome_quote_sha256",
    "check_flags",
    "state",
    "cause",
    "kept_by",
    "pass_id",
    "judged_version",
)


async def test_a_decision_an_older_build_mined_is_backfilled(org: str) -> None:
    """Fails when the backfill leaves an extractor row without an edge, writes one that
    claims a revision or quotes it never read, or writes it again on its next run."""
    ns = "decisions"
    await lineage.add(org, ns, URI)
    citation = f"knowledge:{ns}/{URI}#{PAGE_READS}"
    key = await lineage.record_as_extractor(org, ns, citation, PAGE_READS, min(OUTCOMES))
    assert await lineage.edges(org, namespace=ns) == []

    assert await lineage.backfill(org, ns) == 1
    (edge,) = await lineage.edges(org, namespace=ns)
    row = (await lineage.rows(org, ns))[key]
    assert (edge["memory_key"], edge["memory_id"], edge["source_uri"], edge["section"]) == (
        key,
        row["memory_id"],
        URI,
        PAGE_READS,
    )
    assert (edge["state"], edge["cause"], edge["doc_revision"], edge["quotes"]) == (
        "live",
        "",
        0,
        "[]",
    )
    assert (edge["judged_version"], edge["doc_user_id"]) == (0, "-")
    assert await lineage.backfill(org, ns) == 0


async def test_the_first_run_after_an_older_build_revises_its_decision(org: str) -> None:
    """Fails when the first mining run on a document reads a decision an older build
    mined there, which has no edge yet, as another writer's: the document's change would
    not reach it, and the sync would settle the revision."""
    ns = "decisions"
    await lineage.add(org, ns, URI)
    await lineage.mine(org, ns, URI)
    await lineage.forget_edges(org)
    rows = await lineage.rows(org, ns)
    (key,) = [k for k, r in rows.items() if r["source_resource_id"].endswith(PAGE_READS)]
    with_file = f"{PAGE_OUTCOME.removesuffix('.')} through src/read/pages.py."
    await lineage.add(org, ns, URI, lineage.DOC.replace(PAGE_OUTCOME, with_file))

    report = await lineage.extract(org, ns, URI)
    assert {r.memory_key: r.action for r in report.records}[key] == "revised", report
    row = (await lineage.rows(org, ns))[key]
    (edge,) = await lineage.edges(org, namespace=ns, memory_key=key)
    assert (edge["memory_id"], edge["state"]) == (row["memory_id"], "live")
    assert json.loads(edge["quotes"])[0]["text"] == with_file


async def test_a_pinned_decision_whose_document_is_gone_reads_source_gone(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a pinned decision whose document was deleted is not kept by the
    backfill, or when a search hit for it or the namespace's worklist does not say its
    source is gone."""
    ns = "decisions"
    await lineage.add(org, ns, URI)
    outcome = "Readers fetch one page of rows at a time."
    citation = f"knowledge:{ns}/{URI}#{PAGE_READS}"
    key = await lineage.record_as_extractor(org, ns, citation, PAGE_READS, outcome)
    await lineage.pin(org, ns, key)
    await lineage.delete(org, ns, URI)

    assert await lineage.backfill(org, ns) == 1
    (edge,) = await lineage.edges(org, namespace=ns)
    assert (edge["state"], edge["kept_by"], edge["cause"]) == ("kept", "pinned", "unknown")

    call = _caller(
        control_plane_url, mint_test_token(org=org, namespaces=[ns], roles=["writer"]), org
    )
    body = {"namespace": ns, "agent": "*", "query": outcome, "top_k": 5}

    def hit() -> dict[str, Any] | None:
        found = [h for h in call("memory.search", body)["results"] if h["memory_key"] == key]
        return found[0] if found else None

    found = wait_until(hit, max_wait=60, description="the decision to be served")
    assert found is not None
    assert found["use_guidance"]["freshness"]["source"] == "missing", found["use_guidance"]
    out = call("namespace.worklist", {"namespace": ns, "kinds": ["evidence_changed"]})
    listed = [(i["memory_key"], i["memory_id"], i["state"]) for i in out["items"]]
    assert listed == [(key, edge["memory_id"], "source_gone")], out


async def test_a_namespace_erasure_stamps_the_edges_quoting_its_documents(org: str) -> None:
    """Fails when an erasure of the documents' namespace leaves another namespace's edge
    holding their quotes or section, changes its state or `changed_at`, leaves an edge of
    the erased namespace, or completes with lineage residue."""
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import handlers

    docs, trunk = "lineage-docs", "lineage-trunk"
    await lineage.add(org, docs, URI)
    await lineage.mine(org, docs, URI)
    citation = f"knowledge:{docs}/{URI}#{PAGE_READS}"
    outcome = min(OUTCOMES)
    key = await lineage.record_as_extractor(org, trunk, citation, PAGE_READS, outcome)
    await lineage.record_mined(org, trunk, key, docs, URI, PAGE_READS, outcome)
    (before,) = await lineage.edges(org, namespace=trunk)
    assert (before["section"], json.loads(before["quotes"])[0]["text"]) == (PAGE_READS, outcome)

    out = await handlers.handle_erasure_request(
        ErasureRequestInput(
            org=org,
            scope_type="namespace_list",
            scope_value=json.dumps({"namespaces": [docs], "purge": True, "external": False}),
            requester="lineage-test",
            purge=True,
            external=False,
        )
    )
    assert out.status == "completed", out
    assert out.residue.get("loom.decision_sources", 0) == 0, out.residue
    assert await lineage.edges(org, namespace=docs) == []
    (after,) = await lineage.edges(org, namespace=trunk)
    assert (after["cause"], after["quotes"], after["check_flags"], after["section"]) == (
        "erasure",
        "[]",
        "[]",
        "",
    )
    assert (after["state"], after["changed_at"], after["memory_id"]) == (
        before["state"],
        before["changed_at"],
        before["memory_id"],
    )


async def test_a_user_erasure_stamps_the_edges_quoting_their_documents(org: str) -> None:
    """Fails when the edges quoting a user's document do not record its uploader, or when
    the user's erasure leaves them holding quotes, a section or the user's id, changes
    their state or `changed_at`, leaves the user's documents, or completes with lineage
    residue."""
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import handlers

    ns, user = "lineage-user", "u-lineage"
    with lineage.as_person(org, [ns], f"{user}@example.com", user):
        await lineage.add(org, ns, URI)
    keys = await lineage.mine(org, ns, URI)
    assert len(keys) == 2
    before = await lineage.edges(org, namespace=ns)
    assert [e["doc_user_id"] for e in before] == [user, user]
    assert all(e["quotes"] != "[]" for e in before)

    out = await handlers.handle_erasure_request(
        ErasureRequestInput(
            org=org, scope_type="user_id", scope_value=user, requester="lineage-test"
        )
    )
    assert out.status == "completed", out
    assert out.residue.get("loom.decision_sources", 0) == 0, out.residue
    after = await lineage.edges(org, namespace=ns)
    assert [
        (e["memory_key"], e["cause"], e["quotes"], e["section"], e["doc_user_id"]) for e in after
    ] == [(e["memory_key"], "erasure", "[]", "", "") for e in before]
    assert [(e["state"], e["changed_at"]) for e in after] == [
        (e["state"], e["changed_at"]) for e in before
    ]
    from server.core.ch import get_client

    left = await get_client().query_one(
        "SELECT count() AS n FROM loom.documents WHERE org = {org:String} AND user_id = {u:String}",
        {"org": org, "u": user},
    )
    assert int((left or {}).get("n") or 0) == 0


async def test_content_authors_name_the_person_who_wrote_the_current_text(org: str) -> None:
    """Fails when the author of a decision's current text is not the person who rewrote it
    after the extractor, or a later tags-only write by the extractor takes it back: a
    revision the authority published without its own actor and content hash would read
    a person's edit as the extractor's, and the lineage worker would retire the row."""
    from server.core import pg
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.app.update import handle_memory_update_by_id
    from server.memory.domain.provenance import pipeline_actor
    from server.memory.domain.trust import row_content_sha256
    from server.memory.store import decision_sources, memory_rows_by_identity_keys
    from tests.integration._eventually import eventually
    from tests.integration._publisher_wait import publisher_wait_s

    ns, person = "lineage-authors", "human:ana@example.com"
    citation = f"knowledge:{ns}/{URI}#{PAGE_READS}"
    key = await lineage.record_as_extractor(org, ns, citation, PAGE_READS, min(OUTCOMES))
    ident = (org, ns, EXTRACTOR_AGENT, "-", "-", key)
    # Read where the last write is: under the Postgres authority ClickHouse may lag.
    memory_id = (await memory_rows_by_identity_keys([ident], sequential=True))[ident].memory_id
    with pipeline_actor(person):
        await handle_memory_update_by_id(
            MemoryUpdateByIdInput(org=org, memory_id=memory_id, value="Readers fetch two pages.")
        )
    with pipeline_actor(SYNC_WORKER_ACTOR):
        await handle_memory_update_by_id(
            MemoryUpdateByIdInput(org=org, memory_id=memory_id, tags=["source-changed"])
        )
    head = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    assert head.value == "Readers fetch two pages." and "source-changed" in head.tags

    async def authors() -> dict[str, str]:
        pairs = [(key, row_content_sha256(head))]
        return await decision_sources.content_authors(org, ns, pairs)

    wait = publisher_wait_s() if pg.enabled() else 15.0
    assert await eventually(authors, max_wait=wait, description="the authors") == {key: person}
