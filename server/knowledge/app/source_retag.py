"""A source's documents tagged again when its `repo` setting changes.

The sync worker runs `retag_repository` at the end of each served source's turn. While
the repository tag the source's documents should carry differs from the one they were
last brought to (`repo_applied` in the sync state, UNFINISHED from a retag's first pass
to its last), it rewrites the tags of a page of its live documents, text untouched, each
under its claim and the required suites' admission of the text it already holds, and the
anchors follow through the write's effects.
"""

from __future__ import annotations

from server.core.ch import sequential_reads
from server.core.pg_lease import PublicationPending
from server.knowledge.app import document_gate, source_claims
from server.knowledge.app.document_effects import WriteContext, after_publish
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, home
from server.knowledge.store import documents
from server.knowledge.store.documents import DocumentRow

RETAG_BATCH = 200  # not a setting: bounds one turn's metadata rewrites
ROUTE = "knowledge.source.retag"
# `repo_applied` from the start of a retag until a pass finishes it: some documents may
# carry the tag it brings them to, so it differs from any tag ('' or `repo:<id>`) the
# setting names next, even the one before
UNFINISHED = "unfinished"


def retagged(tags: list[str], repo_tag: str) -> list[str]:
    """`tags` with every `repo:` tag replaced by `repo_tag` (none for ''), second as the
    sync writes it."""
    kept = [t for t in tags if not t.startswith("repo:")]
    return [*kept[:1], repo_tag, *kept[1:]] if repo_tag else kept


def _repo_tags(tags: list[str]) -> list[str]:
    return sorted(t for t in tags if t.startswith("repo:"))


async def retag_repository(src: KnowledgeSource, repo_tag: str, applied: str) -> bool:
    """Tag up to RETAG_BATCH of the source's live documents with `repo_tag` ('' none)
    while `applied`, the tag its documents were last brought to, differs. True once
    every document carries it: no candidate was left and none was busy or held."""
    if repo_tag == applied:
        return True
    namespace, tag = home(src)
    want = [repo_tag] if repo_tag else []
    uris = await documents.retag_candidates(
        src.org, namespace, tag=tag, actor=SYNC_WORKER_ACTOR, repo_tags=want, limit=RETAG_BATCH
    )
    done = True
    for uri in uris:
        done = await _retag_one(src, namespace, uri, tag, repo_tag) and done
    return done and len(uris) < RETAG_BATCH


async def _retag_one(
    src: KnowledgeSource, namespace: str, uri: str, tag: str, repo_tag: str
) -> bool:
    """Rewrite one document's tags under its claim; False when another writer holds it
    or a required suite holds the row."""
    # not served: a retag rewrites tags over the same text
    async with source_claims.claim_source(src.org, namespace, uri, wait_s=0) as held:
        if not held:
            return False
        with sequential_reads():
            doc = await documents.get_one(src.org, namespace, uri)
        if doc is None or not _still_owed(doc, tag, repo_tag):
            return True
        row = documents.build_document_row(
            doc,
            version=documents.version_past(doc.version),
            tags=retagged(list(doc.tags), repo_tag),
        )
        # The row holds its head's title and text, so the read admits it. One it holds
        # (the head moved under a writer that takes no claim) is the next turn's.
        admission = await document_gate.admit(
            src.org, namespace, [(uri, str(row["content_sha256"]))]
        )
        if admission.held:
            return False
        try:
            await documents.insert_one(row, admission=admission, over=doc.version)
        except PublicationPending:  # committed; the worker publishes it
            return True
        await after_publish(
            WriteContext.stored(row, route=ROUTE, actor=SYNC_WORKER_ACTOR, prior=doc)
        )
    return True


def _still_owed(doc: DocumentRow, tag: str, repo_tag: str) -> bool:
    """The source's sync wrote `doc` and its repository tag is not `repo_tag`."""
    want = [repo_tag] if repo_tag else []
    return doc.actor == SYNC_WORKER_ACTOR and tag in doc.tags and _repo_tags(doc.tags) != want
