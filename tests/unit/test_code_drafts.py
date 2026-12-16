"""The code drafter's knowledge-plane seam: `write_code_draft` sends every document through
the route that holds it as a draft, stamped as Loom's at the caller's request, and refuses
to report a publish; `code_draft_states` tells what waits, what is live and what a person
rejected at each address, from two reads; `purpose_lines` gives an index page each
module's purpose line, seeing the call's own drafts; `refuse_protected` refuses an agent
on a protected address as the write does, before any text is made."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import DocumentLockedError
from server.knowledge.api.models_knowledge import KnowledgeUpsertOutput
from server.knowledge.app import code_drafts, document_rules
from server.knowledge.app import drafts as drafts_app
from server.knowledge.domain import drafts
from server.knowledge.domain.code_doc_meta import CodeDocMeta, meta_json
from server.knowledge.domain.document_review import ProtectedPrefix, ReviewRules
from server.knowledge.domain.drafts import DraftRow, Live
from server.knowledge.store import document_drafts as store
from server.knowledge.store.documents import DocumentRow

AT = datetime(2026, 3, 4, 5, 6, 7)
URI = "code-doc:src"
DRAFT_ID = "00000000-0000-4000-8000-000000000001"


def _meta(digest: str, drafted: str = "b" * 64) -> CodeDocMeta:
    return CodeDocMeta(
        digest=digest,
        commit="4be1c2d0a9f3",
        drafted_sha256=drafted,
        paths=("src",),
        tree_root="",
        purpose="",
    )


def _answer(outcome: str, draft_id: str = DRAFT_ID) -> KnowledgeUpsertOutput:
    return KnowledgeUpsertOutput(
        doc_id="",
        chunks_created=0,
        chunks_superseded=0,
        embedding_model="fake",
        embedding_dim=8,
        namespace="ns",
        source_uri=URI,
        outcome=outcome,
        revision=0,
        draft_id=draft_id,
        content_sha256="c" * 64 if draft_id else "",
    )


async def _write(monkeypatch: pytest.MonkeyPatch, answer: KnowledgeUpsertOutput) -> Any:
    sent: dict[str, Any] = {}

    async def upsert(body: Any, **kw: Any) -> KnowledgeUpsertOutput:
        sent.update(kw, body=body)
        return answer

    monkeypatch.setattr(code_drafts.writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(drafts_app.settings, "public_base_url", "https://loom.example.com")
    result = await code_drafts.write_code_draft(
        "o",
        "ns",
        URI,
        title="src",
        content="# src\n",
        tags=["source-kind:code_doc"],
        metadata=meta_json(_meta("a" * 64)),
        change_note="Drafted from the code index",
        expected_draft_sha256=None,
    )
    return result, sent


async def test_write_code_draft_sends_the_route_and_the_drafter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, sent = await _write(monkeypatch, _answer("draft"))
    assert sent["review_route"] == "internal:code_draft"
    assert sent["drafted_by"] == drafts.CODE_DRAFT_AGENT
    assert sent["duplicate_hints"] is False
    body = sent["body"]
    assert (body.source_class, body.source_uri, body.tags) == (
        "derived",
        URI,
        ["source-kind:code_doc"],
    )
    assert body.metadata == meta_json(_meta("a" * 64))
    assert (result.outcome, result.draft_id, result.base_revision) == ("draft", DRAFT_ID, 0)
    assert result.review_url.startswith("https://loom.example.com/library?")
    assert result.review_url.endswith(f"&draft={DRAFT_ID}")


async def test_an_unchanged_write_names_no_review(monkeypatch: pytest.MonkeyPatch) -> None:
    result, _ = await _write(monkeypatch, _answer("unchanged", draft_id=""))
    assert (result.outcome, result.draft_id, result.review_url) == ("unchanged", "", "")


async def test_write_code_draft_refuses_a_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(AssertionError):
        await _write(monkeypatch, _answer("published", draft_id=""))


def _draft(n: int, actor: str, *, state: str = "open", digest: str = "", **over: Any) -> DraftRow:
    return DraftRow(
        **{
            "org": "o",
            "namespace": "ns",
            "source_uri": URI,
            "draft_id": f"00000000-0000-4000-8000-00000000000{n}",
            "agent": drafts.CODE_DRAFT_AGENT,
            "user_id": "-",
            "session_id": "-",
            "actor": actor,
            "token_creator": "",
            "title": "src",
            "description": "",
            "content": "",
            "tags": (),
            "metadata": json.dumps(meta_json(_meta(digest)) if digest else {}),
            "source_class": "derived",
            "content_sha256": "c" * 64,
            "change_note": "",
            "base_revision": 0,
            "replaces": (),
            "derived_from": "",
            "state": state,
            "state_note": "",
            "decided_by": "",
            "decided_channel": "",
            "decided_at": None,
            "published_revision": 0,
            "clears": (),
            "keeps_open": (),
            "anchor_commits": (),
            "created_at": AT,
            "updated_at": AT + timedelta(minutes=n),
            "version": n,
            "bytes": 6,
        }
        | over
    )


def _states(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[DraftRow],
    heads: dict[str, drafts_app.LiveHead],
) -> None:
    monkeypatch.setattr(store, "of_documents", AsyncMock(return_value=rows))
    monkeypatch.setattr(drafts_app, "live_heads", AsyncMock(return_value=heads))


async def test_states_pick_the_own_open_draft_and_the_last_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Newest first, as the store reads them: the requester's own open draft, the newest
    waiting one, every open digest, and the newest decided one when a person rejected it.
    An agent's draft at the address is none of them."""
    bob = _draft(3, "human:bob", digest="b" * 64)
    alice = _draft(2, "human:alice", digest="a" * 64)
    rejected = _draft(
        4,
        "human:dave",
        state="rejected",
        digest="d" * 64,
        decided_by="human:carol",
        decided_at=AT + timedelta(hours=1),
        state_note="covered elsewhere",
    )
    published = _draft(1, "human:dave", state="published", decided_at=AT)
    theirs = _draft(5, "process:bot", agent="claude-code")
    _states(monkeypatch, [theirs, rejected, bob, alice, published], {})
    state = (await code_drafts.code_draft_states("o", "ns", [URI], requester="human:alice"))[URI]
    assert state.own_open == alice and state.waiting == bob
    assert state.open_digests == {"a" * 64, "b" * 64}
    assert state.rejected == code_drafts.Rejection(
        by="human:carol", at=AT + timedelta(hours=1), note="covered elsewhere", digest="d" * 64
    )
    assert (state.live_revision, state.live_meta, state.live_is_drafted) == (0, None, False)


async def test_a_publish_after_a_rejection_clears_it_and_a_live_document_outdates_drafts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejected = _draft(1, "human:dave", state="rejected", decided_at=AT, decided_by="human:c")
    published = _draft(2, "human:dave", state="published", decided_at=AT + timedelta(hours=1))
    waiting = _draft(3, "human:alice", digest="a" * 64)
    head = drafts_app.LiveHead(Live(True, 1), meta_json(_meta("e" * 64)), "f" * 64)
    _states(monkeypatch, [waiting, published, rejected], {URI: head})
    state = (await code_drafts.code_draft_states("o", "ns", [URI], requester="human:alice"))[URI]
    assert state.rejected is None
    assert (state.own_open, state.waiting, state.open_digests) == (None, None, frozenset())
    assert state.live_revision == 1 and state.live_meta == _meta("e" * 64)


@pytest.mark.parametrize(
    ("metadata", "sha", "drafted"),
    [
        (meta_json(_meta("e" * 64, drafted="f" * 64)), "f" * 64, True),
        (meta_json(_meta("e" * 64, drafted="f" * 64)), "0" * 64, False),  # people edited it
        ({}, "f" * 64, False),  # no code metadata: text people wrote
    ],
)
async def test_live_text_is_the_drafted_text_only_with_an_equal_sha(
    monkeypatch: pytest.MonkeyPatch, metadata: dict[str, Any], sha: str, drafted: bool
) -> None:
    head = drafts_app.LiveHead(Live(True, 2), metadata, sha)
    _states(monkeypatch, [], {URI: head})
    states = await code_drafts.code_draft_states("o", "ns", [URI, "code-doc:other"], requester="x")
    assert states[URI].live_is_drafted is drafted
    assert states["code-doc:other"].live_revision == 0


async def test_purpose_lines_read_the_calls_own_drafts(monkeypatch: pytest.MonkeyPatch) -> None:
    """An index page is written in the call that drafted its last modules, so both reads
    see the caller's own writes. Each address: its newest open code draft's purpose, else
    the live document's, else None (not drafted yet)."""
    seen: list[bool] = []
    drafted = replace(_meta("a" * 64), purpose="Takes uploads.")
    live = replace(_meta("b" * 64), purpose="Reads books.")

    async def of_documents(*_a: Any, **_k: Any) -> list[DraftRow]:
        seen.append(sequential_reads_active())
        return [_draft(1, "human:alice", metadata=json.dumps(meta_json(drafted)))]

    async def head_labels(*_a: Any, **_k: Any) -> dict[str, dict[str, Any]]:
        seen.append(sequential_reads_active())
        return {"code-doc:lib": {"revision": 1, "metadata": json.dumps(meta_json(live))}}

    monkeypatch.setattr(store, "of_documents", of_documents)
    monkeypatch.setattr(code_drafts.documents_repo, "head_labels", head_labels)
    lines = await code_drafts.purpose_lines("o", "ns", [URI, "code-doc:lib", "code-doc:new"])
    assert lines == {URI: "Takes uploads.", "code-doc:lib": "Reads books.", "code-doc:new": None}
    assert seen == [True, True]


async def test_refuse_protected_judges_an_agent_as_the_write_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before any text is made: an agent under a protected prefix, or on a protected
    document, is refused with the write's 423; elsewhere it passes; a person passes with
    no read."""
    lib = DocumentRow(
        org="o",
        namespace="ns",
        source_uri="code-doc:lib",
        doc_id="d",
        content="# lib",
        version=1,
        ingested_at=AT,
        protected_by="human:bob",
        protected_at=AT,
    )
    read: list[str] = []

    async def get_one(_org: str, _ns: str, uri: str, **_k: Any) -> Any:
        read.append(uri)
        return lib if uri == lib.source_uri else None

    async def rules_for_many(_org: str, namespaces: Any, **_k: Any) -> dict[str, ReviewRules]:
        prefix = ProtectedPrefix("code-doc:svc/", "human:bob", AT)
        return dict.fromkeys(namespaces, ReviewRules(protected_prefixes=(prefix,)))

    monkeypatch.setattr(code_drafts.documents_repo, "get_one", get_one)
    monkeypatch.setattr(document_rules, "rules_for_many", rules_for_many)
    monkeypatch.setattr(document_rules, "review_actor", lambda: "human:dana")
    await code_drafts.refuse_protected("o", "ns", "code-doc:svc/a")
    assert read == []
    monkeypatch.setattr(document_rules, "review_actor", lambda: "agent:claude")
    for uri, prefix in (("code-doc:svc/a", "code-doc:svc/"), ("code-doc:lib", None)):
        with pytest.raises(DocumentLockedError) as refused:
            await code_drafts.refuse_protected("o", "ns", uri)
        assert refused.value.extra["protected_by"] == "human:bob"
        assert refused.value.extra["prefix"] == prefix
    await code_drafts.refuse_protected("o", "ns", "code-doc:other")
    assert read == ["code-doc:svc/a", "code-doc:lib", "code-doc:other"]
