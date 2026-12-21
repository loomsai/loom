"""The code drafter's writes and reads of the knowledge plane: a document drafted from
code is stored only through `write_code_draft`, which holds it as a draft for any caller
(route `internal:code_draft`), and what to write is decided from `code_draft_states`
and `refuse_protected`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from server.core.ch import own_write_reads
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import document_rules, writes
from server.knowledge.app import drafts as drafts_app
from server.knowledge.domain import code_doc_meta, document_review, drafts
from server.knowledge.domain.code_doc_meta import CodeDocMeta
from server.knowledge.domain.drafts import DraftRow, Live
from server.knowledge.domain.sources import json_object
from server.knowledge.store import document_drafts as draft_store
from server.knowledge.store import documents as documents_repo

# The first migration merged after this reader: a replica whose build holds it reads a
# code draft of a new address as open (rolling upgrades, "Drafts from code"). The highest
# migration on origin/main at merge, plus one; tests/unit/test_code_draft_reader_migration.py.
CODE_DRAFT_READER_MIGRATION: Final = 252

ROUTE: Final = "internal:code_draft"

# The most addresses `purpose_lines` reads a call: an index page's modules.
PURPOSE_LINES_MAX: Final = 500  # not a setting: equals draft_doc.INDEX_MODULES_MAX

CodeDraftOutcome = Literal["draft", "unchanged", "conflict"]


@dataclass(frozen=True, slots=True)
class Rejection:
    by: str  # decided_by, the person's actor
    at: datetime  # decided_at, UTC
    note: str  # the reject note
    digest: str  # the rejected draft's CodeDocMeta.digest; "" when its metadata is malformed


@dataclass(frozen=True, slots=True)
class CodeDraftState:
    source_uri: str
    open_digests: frozenset[str]  # digests of every effective-open code draft of the address
    own_open: DraftRow | None  # the requester's newest effective-open code draft
    waiting: DraftRow | None  # the newest effective-open code draft by anyone
    live_revision: int  # 0 when nothing is live
    live_meta: CodeDocMeta | None  # the live document's `loom_code_doc`
    live_is_drafted: bool  # the live text is the text last drafted (its hash is the meta's)
    rejected: Rejection | None  # the newest decided code draft of the keep window, if rejected


@dataclass(frozen=True, slots=True)
class CodeDraftResult:
    outcome: CodeDraftOutcome
    draft_id: str  # "" with no draft
    content_sha256: str
    base_revision: int
    review_url: str  # where a person reviews the draft; "" with no draft


async def write_code_draft(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    title: str,
    content: str,
    tags: list[str],
    metadata: dict[str, Any],
    change_note: str,
    expected_draft_sha256: str | None,
) -> CodeDraftResult:
    """Hold the text as a draft the caller requested and the code drafter wrote
    (`drafts.CODE_DRAFT_AGENT`, class `derived`), the first version too: only a person
    publishes it. The shared limits count it on the caller (DraftLimitError 409), and an
    agent's write on a protected address is refused (423), as for any write."""
    out = await writes.handle_knowledge_upsert(
        KnowledgeUpsertInput(
            org=org,
            namespace=namespace,
            source_uri=source_uri,
            title=title,
            content=content,
            tags=tags,
            metadata=metadata,
            change_note=change_note,
            source_class="derived",
            expected_draft_sha256=expected_draft_sha256,
        ),
        review_route=ROUTE,
        drafted_by=drafts.CODE_DRAFT_AGENT,
        duplicate_hints=False,
    )
    # The route never publishes (tests/unit/test_document_review_routes.py). A broken
    # `decide` is reported here, after the revision it published is live.
    if out.outcome not in ("draft", "unchanged", "conflict"):
        raise AssertionError(f"{ROUTE} answered {out.outcome} for {source_uri}")
    return CodeDraftResult(
        outcome=out.outcome,
        draft_id=out.draft_id,
        content_sha256=out.content_sha256,
        base_revision=out.revision or 0,
        review_url=(
            drafts_app.review_link(namespace, source_uri, out.draft_id) if out.draft_id else ""
        ),
    )


async def refuse_protected(org: str, namespace: str, source_uri: str) -> None:
    """Raise the 423 `write_code_draft` would answer the caller at `source_uri`, an agent on
    a protected document or under a protected prefix, before any text is made for it: the
    protection does not depend on the text. A person passes with no read."""
    # not served: the prior row a protection refusal judges; no text leaves it
    actor = document_rules.review_actor()
    if document_review.is_person(actor):
        return
    prior = await documents_repo.get_one(org, namespace, source_uri, include_superseded=True)
    await document_rules.judge(
        ROUTE, org=org, namespace=namespace, uri=source_uri, actor=actor, prior=prior
    )


async def code_draft_states(
    org: str, namespace: str, source_uris: Sequence[str], *, requester: str
) -> dict[str, CodeDraftState]:
    """For each address: its open code drafts' digests, the `requester`'s own open one, the
    newest waiting one, the live document's revision and code metadata, whether its live
    text is the drafted text, and the newest decided code draft when it was rejected. Two
    reads whatever the count, each seeing the caller's own writes: the drafts of the keep
    window and the live documents."""
    since = naive_utc_now_ms() - timedelta(days=drafts.DRAFT_KEEP_DAYS)
    with own_write_reads():
        rows, heads = await asyncio.gather(
            draft_store.of_documents(org, namespace, source_uris, since=since),
            drafts_app.live_heads(org, namespace, source_uris),
        )
    by_uri: dict[str, list[DraftRow]] = {}
    for r in rows:  # newest first, as read
        if drafts.drafted_from(r) == "code":
            by_uri.setdefault(r.source_uri, []).append(r)
    return {uri: _state(uri, by_uri.get(uri, []), heads.get(uri), requester) for uri in source_uris}


async def purpose_lines(
    org: str, namespace: str, source_uris: Sequence[str]
) -> dict[str, str | None]:
    """Each address's purpose line for an index page: the newest effective-open code
    draft's, else the live document's ('' when it states none); None when the address has
    neither (not drafted yet). Two reads without text, at most PURPOSE_LINES_MAX
    addresses, each seeing the caller's own writes: a tree writes its index page in the
    call that drafted its last modules."""
    uris = list(dict.fromkeys(source_uris))[:PURPOSE_LINES_MAX]
    if not uris:
        return {}
    since = naive_utc_now_ms() - timedelta(days=drafts.DRAFT_KEEP_DAYS)
    with own_write_reads():
        rows, heads = await asyncio.gather(
            draft_store.of_documents(org, namespace, uris, since=since),
            documents_repo.head_labels(org, namespace, uris),
        )
    lines: dict[str, str | None] = {}
    for r in rows:  # newest first, as read
        if r.source_uri in lines or drafts.drafted_from(r) != "code":
            continue
        head = heads.get(r.source_uri)
        live = Live(True, int(head.get("revision") or 0)) if head is not None else Live(False, 0)
        if drafts.effective_state(r, live) == "open" and (meta := _draft_meta(r)) is not None:
            lines[r.source_uri] = meta.purpose
    for uri, head in heads.items():
        if uri not in lines:
            raw = head.get("metadata")
            meta = code_doc_meta.meta_of(
                raw if isinstance(raw, dict) else json_object(str(raw or ""))
            )
            lines[uri] = meta.purpose if meta is not None else ""
    return {uri: lines.get(uri) for uri in uris}


def _state(
    uri: str, rows: list[DraftRow], head: drafts_app.LiveHead | None, requester: str
) -> CodeDraftState:
    live = head.live if head is not None else Live(False, 0)
    open_ = [r for r in rows if drafts.effective_state(r, live) == "open"]
    decided = [r for r in rows if r.state in ("published", "rejected")]
    last = max(decided, key=lambda r: r.decided_at or r.updated_at, default=None)
    meta = code_doc_meta.meta_of(head.metadata) if head is not None else None
    return CodeDraftState(
        source_uri=uri,
        open_digests=frozenset(m.digest for r in open_ if (m := _draft_meta(r)) is not None),
        own_open=next((r for r in open_ if r.actor == requester), None),
        waiting=open_[0] if open_ else None,
        live_revision=live.revision,
        live_meta=meta,
        live_is_drafted=(
            head is not None and meta is not None and head.content_sha256 == meta.drafted_sha256
        ),
        rejected=_rejection(last) if last is not None and last.state == "rejected" else None,
    )


def _draft_meta(row: DraftRow) -> CodeDocMeta | None:
    return code_doc_meta.meta_of(json.loads(row.metadata or "{}"))


def _rejection(row: DraftRow) -> Rejection:
    meta = _draft_meta(row)
    return Rejection(
        by=row.decided_by,
        at=row.decided_at or row.updated_at,
        note=row.state_note,
        digest=meta.digest if meta is not None else "",
    )
