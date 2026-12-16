"""The documents leg of the code ingest pass: a repository's Markdown files as documents.

A repository whose maintainer turned the option on (`code.repo.set_documents`, the
`repo_documents` state row of its trunk code namespace) has one document a Markdown
file its globs select, at `repo-doc:<repo id>:<path>` in that namespace, written by this
module's actor with class `imported`, tagged `source-kind:repo_file` and `repo:<repo id>`,
with a link to the code host from the option's template and the date of the commit that
last changed the path. The pass already holds the tree, so the leg reads no second
clone and no credential.

One comparison brings the tree over. When the head, the option and the entry's deny
rules are the ones `repo_documents_head` records, nothing is read. Otherwise: one
`ls_tree_blobs` at the head, the paths the globs select, the stored documents under the
address prefix in keyset pages, and only the files whose blob id or link differs from
the stored one are read and written; a document of this actor whose path left the tree
or the selection is retired. A path the entry's deny rules refuse (its `exclude` globs,
its ignore file, the `.gitattributes` patterns: `denylist.Denylist.reason`) is not
selected, whatever the globs say; the entry's path prefixes do not narrow the selection,
since a README and a docs folder sit outside a source scope. A document another writer
holds at such an address is never overwritten or retired. The head row is written once
the tree is brought over, so a pass its budget cut repeats the comparison and writes
nothing twice; the mirror is a cache, and a replica that cloned it again compares with
the same stored documents.

Off, or on an entry that is no longer the repository's trunk, the same comparison runs
with nothing selected: it retires the documents the leg wrote.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any

from server.auth.context import current_auth_var
from server.code.app.index import gitrepo
from server.code.app.index.denylist import denylist_for, load_denylist
from server.code.app.index.pass_budget import CodeIngestResult, PassBudget
from server.code.domain.index import repo_documents as docs
from server.code.domain.index.repos import repo_members
from server.core.errors import HoldsUnreadableError, LegalHoldError, ValidationError
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import KnowledgeDeleteInput, KnowledgeUpsertInput
from server.knowledge.app import address_copies, writes
from server.knowledge.domain import convert
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR as ACTOR
from server.memory.domain.provenance import pipeline_actor
from server.observability import audit
from server.settings import settings
from server.workers import pass_context

logger = logging.getLogger("loom.workers.code_ingest")

# Stored documents one comparison page reads.
COPIES_PAGE = 1000  # not a setting: a page; any size compares the same documents


@contextlib.contextmanager
def _as_pipeline() -> Iterator[None]:
    """Writes in the block are the leg's own: `ACTOR`, and no end user. A pass that
    `code.refresh` runs carries its caller's token, which would otherwise author them."""
    bound = current_auth_var.set(None)
    try:
        with pipeline_actor(ACTOR):
            yield
    finally:
        current_auth_var.reset(bound)


def _is_trunk(cfg: Any) -> bool:
    members = repo_members(cfg.org, cfg.repo)
    return bool(members) and members[0].namespace == cfg.namespace


def _entry_rules(cfg: Any) -> str:
    """The entry's own path deny rules, which the head row's digest covers beside the
    option: a change of either repeats the comparison at an unchanged commit. The ignore
    file's lines and the `.gitattributes` patterns change only with the commit."""
    deny = denylist_for(cfg)
    return json.dumps(
        [
            list(deny.patterns),
            deny.builtin,
            deny.include_contrib,
            list(deny.contrib_paths),
            cfg.ignore_file,
        ]
    )


async def _refusal(cfg: Any, head: str, tree: Mapping[str, str]) -> Callable[[str], str]:
    """Why the entry's deny rules keep a path out of the code index at `head`, '' when
    they take it. The ignore file and `.gitattributes` are read only when the tree
    holds them."""

    async def show(git_dir: str, sha: str, name: str, *, max_bytes: int) -> bytes | None:
        if name not in tree:
            return None
        return await gitrepo.show_file(git_dir, sha, name, max_bytes=max_bytes)

    return (await load_denylist(cfg, head, show)).reason


def _current(
    options: docs.Options, cfg: Any, path: str, blob: str, *, revision: str, link: str, commit: str
) -> bool:
    """Whether a stored document is the file at `blob` under the option's template:
    its revision is the blob id, and its link is the template's value at the commit it
    was read at."""
    wanted = docs.link(options.link_template, branch=cfg.git_branch, path=path, commit=commit)
    return revision == blob and link == (wanted or "")


def _stored(doc: Any) -> dict[str, str]:
    """The revision, link and commit a document row's `metadata` names."""
    try:
        held = json.loads(doc.metadata or "{}")
    except ValueError:
        held = {}
    if not isinstance(held, dict):
        held = {}
    return {
        "revision": str(held.get("source_revision") or ""),
        "link": str(held.get("source_link") or ""),
        "commit": str(held.get("repo_commit") or ""),
    }


async def run(cfg: Any, repo: Any, head: str, budget: PassBudget, result: CodeIngestResult) -> None:
    """The leg for one entry of the pass, under the pass's lease and budget."""
    state = await repo.all_state(cfg.org, cfg.namespace)
    options = docs.parse((state.get(docs.STATE_KEY) or {}).get("detail"))
    if options is None:
        return  # the option was never set here: nothing is read
    row = state.get(docs.HEAD_KEY) or {}
    was = docs.brought(row.get("value"), row.get("detail"))
    on = options.enabled and _is_trunk(cfg)
    target = head if on else ""
    digest = options.digest(_entry_rules(cfg))
    if was.head == target and was.digest == digest:
        return
    rid = docs.repo_id(cfg.git_remote, cfg.repo)
    if not rid:
        return  # no host, owner and name: its files have no address
    wanted: dict[str, str] = {}
    left_out = 0
    if on:
        tree = await gitrepo.ls_tree_blobs(cfg.git_dir, head)
        refused = await _refusal(cfg, head, tree)
        wanted, left_out = docs.selected(
            {path: blob for path, blob in tree.items() if not refused(path)},
            options.paths,
            settings.knowledge_source_max_documents,
        )
    compared = await _compare(cfg, rid, options, wanted, budget)
    if compared is None:
        result.cut(f"{cfg.namespace}:documents", cfg=cfg)
        return
    kept, changed, gone = compared
    done = 0
    for uri in gone:
        if budget.exhausted():
            result.cut(f"{cfg.namespace}:documents@retire {done}/{len(gone)}", cfg=cfg)
            return
        await _retire(cfg, uri)
        done += 1
    written = 0
    for i, path in enumerate(changed):
        if budget.exhausted():
            result.cut(f"{cfg.namespace}:documents@{i}/{len(changed)}", cfg=cfg)
            return
        written += await _write(cfg, rid, options, head, path, changed[path])
    prefix = docs.address_prefix(rid)
    if await address_copies.owed(cfg.org, cfg.namespace, prefix, ACTOR):
        # A page read now would miss the commit that waits: the head stays, and the
        # next pass compares again.
        return
    now = docs.Brought(head=target, count=kept + written, left_out=left_out, digest=digest)
    await repo.set_state(cfg.org, cfg.namespace, docs.HEAD_KEY, now.head, detail=now.detail())
    logger.info(
        "code_ingest: documents of %s at %s: %d written, %d retired, %d unchanged, %d left out",
        cfg.label,
        target[:12] or "off",
        written,
        len(gone),
        kept,
        left_out,
    )


async def _compare(
    cfg: Any, rid: str, options: docs.Options, wanted: dict[str, str], budget: PassBudget
) -> tuple[int, dict[str, str], list[str]] | None:
    """The stored documents under the repository's prefix against `wanted` (path ->
    blob id), read in keyset pages: (how many of the leg's documents are current, the
    paths to write with their blob ids in path order, the addresses of the leg's
    documents to retire); None when the budget ended before the last page. A document
    another writer holds is in none of the three."""
    prefix = docs.address_prefix(rid)
    missing = dict(wanted)
    stale: dict[str, str] = {}
    gone: list[str] = []
    kept = 0
    after = ""
    while True:
        if budget.exhausted():
            return None
        copies = await address_copies.page(cfg.org, cfg.namespace, prefix, after, COPIES_PAGE)
        for copy in copies:
            path = copy.source_uri[len(prefix) :]
            blob = missing.pop(path, None)
            if copy.actor != ACTOR:
                continue
            if blob is None:
                gone.append(copy.source_uri)
            elif _current(
                options,
                cfg,
                path,
                blob,
                revision=copy.revision,
                link=copy.link,
                commit=copy.commit,
            ):
                kept += 1
            else:
                stale[path] = blob
        if len(copies) < COPIES_PAGE:
            break
        after = copies[-1].source_uri
    changed = {**missing, **stale}
    return kept, {path: changed[path] for path in sorted(changed)}, gone


async def _retire(cfg: Any, uri: str) -> bool:
    """Retire the document at `uri` when it is still the leg's, with the audit row the
    transport would have written for `knowledge.delete`."""
    doc = await address_copies.held(cfg.org, cfg.namespace, uri)
    if doc is None or doc.actor != ACTOR:
        return False
    pass_context.check_stop()  # a stopped pass or a lost lease writes nothing
    try:
        with _as_pipeline():
            out = await writes.handle_knowledge_delete(
                KnowledgeDeleteInput(org=cfg.org, namespace=cfg.namespace, source_uri=uri),
                review_route="internal:repo-documents",
            )
        deleted = out.deleted
    except PublicationPending:  # the delete is committed; the delivery worker publishes it
        deleted = True
    except (LegalHoldError, HoldsUnreadableError) as e:  # kept; a later pass retires it once free
        logger.info("repo document %s kept: %s", uri, e.code)
        return False
    if deleted:
        await audit.emit(
            "knowledge.delete",
            org=cfg.org,
            namespace=cfg.namespace,
            actor=ACTOR,
            subject={"source_uri": uri},
        )
    return deleted


async def _write(cfg: Any, rid: str, options: docs.Options, head: str, path: str, blob: str) -> int:
    """Write the file at `path` as its document; 1 when the leg's document of it is
    current afterwards, 0 when the address is another writer's or the file is not a
    document (larger than a source's file bound, empty, or refused by the document
    store)."""
    uri = docs.address(rid, path)
    doc = await address_copies.held(cfg.org, cfg.namespace, uri)
    if doc is not None:
        if doc.actor != ACTOR:
            return 0  # another writer took the address since the page was read
        if _current(options, cfg, path, blob, **_stored(doc)):
            return 1  # written by a pass the page read did not see yet
    try:
        data = await gitrepo.show_file(
            cfg.git_dir, head, path, max_bytes=settings.knowledge_source_sync_max_file_bytes
        )
    except gitrepo.BlobTooLarge:
        data = None
    text = (data or b"").decode("utf-8", "replace")
    if not text.strip():
        if doc is not None:
            await _retire(cfg, uri)
        return 0
    last = await gitrepo.last_commit(cfg.git_dir, head, path)
    request = KnowledgeUpsertInput(
        org=cfg.org,
        namespace=cfg.namespace,
        source_uri=uri,
        content=text,
        title=docs.title_of(path, text),
        description=convert.description_of(text),
        tags=[docs.KIND_TAG, f"repo:{rid}"],
        metadata={
            "source_kind": "repo_file",
            "source_revision": blob,
            "repo_path": path,
            "repo_commit": head,
            # the commit that last changed the file and its author: a mark this revision
            # closes records them
            "repo_commit_changed": last.sha if last else "",
            "repo_commit_author": last.author if last else "",
            "media_type": docs.MEDIA_TYPE,
        },
        source_link=docs.link(options.link_template, branch=cfg.git_branch, path=path, commit=head),
        source_modified_at=(
            datetime.fromtimestamp(last.time, UTC).isoformat() if last is not None else None
        ),
        source_class="imported",
    )
    pass_context.check_stop()  # a stopped pass or a lost lease writes nothing
    try:
        with _as_pipeline(), contextlib.suppress(PublicationPending):
            # No caller reads the answer, so the write runs no duplicate read.
            await writes.handle_knowledge_upsert(
                request, duplicate_hints=False, review_route="internal:repo-documents"
            )
    except ValidationError as e:
        logger.warning("code_ingest: %s of %s is not stored as a document: %s", path, cfg.label, e)
        return 0
    return 1
