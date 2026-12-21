"""The documents leg of the code ingest pass: a repository's Markdown files as documents.

A repository whose maintainer turned the option on (`code.repo.set_documents`, the
`repo_documents` state row of its trunk code namespace) has one document a Markdown
file its globs select, at `repo-doc:<repo id>:<path>` in that namespace or in the
collection the option names, written by this module's actor with class `imported`,
tagged `source-kind:repo_file`, `repo:<repo id>` and the option's `path:` facets, with a
link from the option's template and link rules, the date of the commit that last
changed the path, and its creation date: the commit that added the path, found once
and carried forward from the stored document. The pass already holds the tree, so the
leg reads no second clone and no credential.

One comparison brings the tree over. When the head, the option, the entry's deny rules,
the repository id and the target are the ones `repo_documents_head` records, and every
document had its creation date, nothing more is read: a collection target costs two
point reads each pass before that short cut, its directory row and the org's
collection tree, which say whether it still takes documents.
Otherwise: one `ls_tree_blobs` at the head, the paths the globs select, the stored
documents under the address prefix in keyset pages, and only the files whose blob id or
link differs from the stored one are read and written; a document of this actor whose
path left the tree or the selection is retired. A path the entry's deny rules refuse
(its `exclude` globs, its ignore file, the `.gitattributes` patterns:
`denylist.Denylist.reason`) is not selected, whatever the globs say; the entry's path
prefixes do not narrow the selection, since a README and a docs folder sit outside a
source scope. A document another writer holds at such an address is never overwritten
or retired. The head row is written once the tree is brought over, so a pass its budget
cut repeats the comparison and writes nothing twice; the mirror is a cache, and a
replica that cloned it again compares with the same stored documents.

The documents follow the entry's id, which the entry names. A comparison under
another id than the head row names, or under a row that names none, reads the
addresses of this actor's documents under every other id before its writes. A file it
writes that has such a document, under no legal hold and with no erasure waiting on
it, replaces it: the write counts as one that retires a live document
(`org_quota.retiring`), so an org at its documents limit admits it, and the former
document is retired right after that write, before the next file. Each file so has its
document under the new id before the former one goes, and while each of these
retirements deletes the org holds at most one document more than the pass found. One
that keeps its document (a legal hold placed since the holds were read, holds that
cannot be read, another revision) leaves the org one document higher until the
retirement after the writes, of this comparison or of a later one, can delete it, and
the holds are read again before each later file of the pass. A file whose former
document is under legal hold or has an erasure waiting on it, or whose namespace's
holds or waiting erasures cannot be read, is written as a new document; the
retirement after the writes deletes the former one unless a hold keeps it.

The document under the new id keeps what was set on the one it replaces. The read
before a file's write names the file's former addresses beside its own. The write
holds the address of the former document it names with its own as one claim, and at an
address that holds no live document it reads the former document again under that
claim, stores the sticky columns it then holds (`documents.STICKY_COLUMNS`: its
protection, its hidden-text choice, its check and anchor switches) as they are stored,
and names it as the document the row is built from; one that is no longer the leg's
live document by then gives none. Of several former documents the protected one gives
them, else the one written last. A live document at the address keeps its own, so no
later pass copies onto it. A former document that was under legal hold when the pass
read the namespace's holds, or whose erasure a released hold still owes, gives none:
an erasure leaves a person's name on a held document and replaces it, once the hold is
released, at the held address alone.

After the writes the comparison retires every other document of this actor at a
`repo-doc:` address of the namespace whose id is not the entry's; a file whose address
under the new id another writer holds keeps no document of the leg. A comparison under
another id than the head row names first writes the row with no id, which is never a
short cut: a pass that is cut while a file has documents under two ids, or under the
former one alone, is repeated whatever id the entry holds next.

A retirement names the revision it read: a document at another revision is kept, as
one under legal hold is, and a later comparison retires it if it is still the leg's. A
retirement a legal hold keeps back is recorded once the comparison's retirements are
done, a cut comparison's too: a `store_retired` deferral under the repository's
`repo:<id>` name with the hold numbers, which the retirement queue owns, so the release
leg cancels it once no hold covers the address. The head row then names the
version of the namespace's holds read before the comparison, and the next pass after
they change compares again, which retires a document no hold keeps any more. A
retirement kept because the holds could not be read leaves the head row as it was, so
the next pass compares again.

Off, on an entry that is no longer the repository's trunk, or on one that names no id,
the same comparison runs with nothing selected: it retires the documents the leg wrote,
under every id.

The target is the trunk, or a collection of the org the option names. A comparison
into a collection retires every document the leg wrote in the trunk, whatever its id,
and compares under the repository's own prefix alone, so another repository's
documents in the same collection are never read or retired. A target or an id that
moves leaves the former collection in the head row's `leaving` list, which the row
names before any write; each comparison retires the leg's documents there under the
former id before it writes the target, and drops a collection from the list once it
holds none of them. A legal hold that keeps one there keeps the pair, and the row's
holds version covers each namespace the comparison retires in. A collection that takes
no documents now (deleted, inactive, a person's own) makes the pass write and retire
nothing: the head row says `collection_unavailable` until a pass finds it again.

Every entry of a remote writes the same addresses, so an entry that is no longer the
trunk reads the trunk's state rows before it leaves a collection. A pair the trunk's
head row names is the trunk's to compare or leave, and drops off the entry's list; one
the trunk's option writes into stays on it, untouched, until the trunk's head row names
it. The entry's pass would otherwise retire the documents the trunk's pass wrote there.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from itertools import batched
from typing import Any

from server.auth import machines
from server.auth.context import current_auth_var
from server.code.app.index import gitrepo
from server.code.app.index.denylist import denylist_for, load_denylist
from server.code.app.index.pass_budget import CodeIngestResult, PassBudget
from server.code.domain.index import repo_documents as docs
from server.code.domain.index.repos import repo_members
from server.core import org_quota
from server.core.ch import get_client
from server.core.errors import HoldsUnreadableError, LegalHoldError, ValidationError
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import KnowledgeDeleteInput, KnowledgeUpsertInput
from server.knowledge.app import (
    address_copies,
    catalog_tags,
    document_removals,
    legal_holds,
    sources,
    writes,
)
from server.knowledge.domain import card_tags, convert, source_fields
from server.knowledge.domain.legal_holds import HoldsUnreadable, repository_record_name
from server.knowledge.domain.removals import RETIREMENT_QUEUE
from server.knowledge.domain.source_controls import new_pass_id
from server.knowledge.domain.sources import DOCUMENTS_BEFORE_GATE, MAX_DOCUMENTS_MIGRATION
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR as ACTOR
from server.memory.domain.provenance import pipeline_actor
from server.observability import audit
from server.settings import settings
from server.workers import pass_context

logger = logging.getLogger("loom.workers.code_ingest")

# Stored documents one comparison page reads.
COPIES_PAGE = 1000  # not a setting: a page; any size compares the same documents
# Files whose creation dates one history read finds, before they are written.
DATES_PAGE = 500  # not a setting: a page; any size finds the same dates
# A repository's files that are documents, at most, whatever the documents bound: each
# comparison page reads the stored copies under FINAL from its first address to the end
# of the repository's, so the comparison reads about the square of the documents.
MAX_DOCUMENTS = 200_000  # not a setting: where that comparison stays in a pass's budget
# The documents bound's default in a build before MAX_DOCUMENTS_MIGRATION, which reads it in
# place of a bound above DOCUMENTS_BEFORE_GATE.
DEFAULT_BEFORE_GATE = 50_000  # not a setting: the previous release's default of the bound


async def _documents_bound() -> int | None:
    """How many of a repository's files are documents, at most: the documents bound, held
    to MAX_DOCUMENTS. Each build's pass retires what its own selection leaves out. Until
    every live process runs MAX_DOCUMENTS_MIGRATION, a bound above DOCUMENTS_BEFORE_GATE
    counts as the older build's default, DEFAULT_BEFORE_GATE, so both builds select and
    retire the same files. None when the fleet cannot be read: held to that default, the
    selection would retire every document past it."""
    bound = settings.knowledge_source_max_documents
    if bound > DOCUMENTS_BEFORE_GATE:
        upgraded = await machines.fleet_state(get_client(), MAX_DOCUMENTS_MIGRATION)
        if upgraded is None:
            return None
        if not upgraded:
            return DEFAULT_BEFORE_GATE
    return min(bound, MAX_DOCUMENTS)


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


@dataclasses.dataclass(slots=True)
class _Keeps:
    """The retirements of one comparison a legal hold kept back, each counted once on the
    pass's result as it is kept and recorded by `record` once the comparison's
    retirements are done: a `store_retired` deferral in its namespace under its
    repository's `repo:<id>` name with the numbers of the holds covering it, owned by
    the retirement queue, so the release leg cancels it once no hold covers the address
    and a later comparison retires the document. The record keeps the leg's actor.
    `result` also records where the comparison was cut."""

    result: CodeIngestResult
    # namespace -> the addresses a hold kept there
    kept: dict[str, set[str]] = dataclasses.field(default_factory=dict)
    # A retirement kept with the holds unread, at the refusal or at `record`: nothing is
    # recorded for it.
    unread: bool = False
    # The retirements of the leg's own documents kept for any reason: a hold, holds
    # unread, another revision.
    stayed: int = 0

    def hold(self, namespace: str, uri: str) -> None:
        """Count the retirement of `uri` in `namespace` a legal hold refused."""
        kept = self.kept.setdefault(namespace, set())
        if uri not in kept:
            kept.add(uri)
            self.result.repo_documents_deferred += 1

    def held(self) -> bool:
        return any(self.kept.values())

    async def record(self, cfg: Any) -> None:
        """Record each kept retirement no record names yet, with the holds covering it
        now: per namespace, one read of its held set, one read of each repository's
        recorded addresses, and one write per repository and `MAX_ADDRESSES` addresses.
        One no hold covers by now is left to the next comparison, which the holds'
        version starts."""
        for namespace in sorted(self.kept):
            if self.kept[namespace]:
                await self._record(cfg.org, namespace, self.kept[namespace])

    async def _record(self, org: str, namespace: str, kept: set[str]) -> None:
        page = document_removals.MAX_ADDRESSES
        found: dict[str, tuple[int, ...]] = {}
        try:
            held = await legal_holds.held_set(org, namespace)
            for part in batched(sorted(kept), page):
                found |= await legal_holds.held_documents(org, namespace, part, held=held)
        except HoldsUnreadable:
            self.unread = True
            return
        by_repo: dict[str, list[str]] = {}
        for uri in found:
            by_repo.setdefault(repository_record_name(docs.rid_of(uri)), []).append(uri)
        pass_id = new_pass_id()
        for name, uris in by_repo.items():
            recorded = await document_removals.deferred_uris(org, namespace, source_name=name)
            for part in batched([uri for uri in uris if uri not in recorded], page):
                await document_removals.defer_restorable(
                    org,
                    namespace,
                    {uri: found[uri] for uri in part},
                    cause="store_retired",
                    source_name=name,
                    pass_id=pass_id,
                    actor=ACTOR,
                    # The commit's file listing decided it; its size is not recorded.
                    decided=document_removals.decided_for(None, "listing"),
                    change_id=RETIREMENT_QUEUE,
                )


def _trunk_of(cfg: Any) -> Any | None:
    """The trunk entry of `cfg`'s repository; None when it has no entry left."""
    members = repo_members(cfg.org, cfg.repo)
    return members[0] if members else None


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


async def _selection(
    cfg: Any, head: str, paths: Sequence[str], bound: int
) -> tuple[dict[str, str], int]:
    """The files at `head` that the entry's deny rules take and `paths` select, at most
    `bound` (path -> blob id), and how many past `bound` were left out."""
    tree = await gitrepo.ls_tree_blobs(cfg.git_dir, head)
    refused = await _refusal(cfg, head, tree)
    return docs.selected(
        {path: blob for path, blob in tree.items() if not refused(path)}, paths, bound
    )


@dataclasses.dataclass(frozen=True, slots=True)
class _Comparison:
    """What one comparison reads and writes under: the entry, its repository id, the
    option, the head, the namespace it writes in (the trunk or the option's collection),
    and whether the head row says an earlier comparison dated every document it kept or
    wrote (`Brought.dated`): a stored document with no creation date then has none that
    history gives."""

    cfg: Any
    rid: str
    options: docs.Options
    head: str
    namespace: str
    dated: bool

    def current(
        self,
        path: str,
        blob: str,
        *,
        revision: str,
        link: str,
        commit: str,
        created: str,
        path_segments: str,
    ) -> bool:
        """Whether a stored document is the file at `blob` under the option: its revision
        is the blob id, its link is the template's value at the commit it was read at
        under the link rules, it carries the option's path facet levels (none written for
        0), and it has its creation date unless an earlier comparison dated them all."""
        wanted = docs.link(
            self.options.link_template,
            branch=self.cfg.git_branch,
            path=path,
            commit=commit,
            rules=self.options.link_rules,
        )
        return (
            revision == blob
            and link == (wanted or "")
            and (self.dated or created != "")
            and (path_segments or "0") == str(self.options.path_tag_segments)
        )


def _stored(doc: Any) -> dict[str, str]:
    """The revision, link, commit, creation date and path facet levels a document row's
    `metadata` names."""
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
        "created": str(held.get(source_fields.CREATED_KEY) or ""),
        "path_segments": str(held.get(docs.PATH_SEGMENTS_KEY) or ""),
    }


async def _collection_live(org: str, namespace: str) -> bool:
    """Whether the collection takes documents now: the org's tree holds it, it is active,
    and it is no person's own."""
    return await sources.place_refusal(org, namespace) is None


def _leaving(was: docs.Brought, place: str, rid: str) -> tuple[tuple[str, str], ...]:
    """The (collection, repository id) pairs the leg's documents may still be in, other
    than where this pass writes them: the ones the head row names, and the collection it
    says holds them when that is not `place` under `rid`. The trunk is never one: a pass
    that writes into a collection retires every document the leg wrote in the trunk."""
    pairs = set(was.leaving)
    old = was.repo_id or rid
    if was.namespace and old:
        pairs.add((was.namespace, old))
    pairs.discard((place, rid))
    return tuple(sorted(pairs))


async def _beside_the_trunk(
    trunk: Any, repo: Any, leaving: tuple[tuple[str, str], ...]
) -> tuple[tuple[tuple[str, str], ...], frozenset[tuple[str, str]]]:
    """For an entry that is no longer the `trunk` entry: its `leaving` pairs without the
    ones the trunk's head row names, which the trunk's pass compares or leaves now, and of
    the rest the ones the trunk's option writes into before its head row names them,
    which wait untouched. A pair of another id than the trunk's holds none of its
    documents."""
    options, was = docs.option_and_head(await repo.all_state(trunk.org, trunk.namespace))
    rid = docs.repo_id(trunk.git_remote, trunk.repo)
    theirs = set(_leaving(was, "", rid))
    kept = tuple(pair for pair in leaving if pair not in theirs)
    if options is None or not (options.enabled and options.collection and rid):
        return kept, frozenset()
    return kept, frozenset(kept) & {(options.collection, rid)}


async def run(cfg: Any, repo: Any, head: str, budget: PassBudget, result: CodeIngestResult) -> None:
    """The leg for one entry of the pass, under the pass's lease and budget."""
    options, was = docs.option_and_head(await repo.all_state(cfg.org, cfg.namespace))
    if options is None:
        return  # the option was never set here: nothing is read
    # Read whatever the option says: unread entries raise here, before any document is
    # read or retired.
    trunk_cfg = _trunk_of(cfg)
    trunk = trunk_cfg is not None and trunk_cfg.namespace == cfg.namespace
    rid = docs.repo_id(cfg.git_remote, cfg.repo)
    on = options.enabled and trunk and bool(rid)  # no id: its files have no address
    # The collection the documents are written into; '' for the trunk.
    place = options.collection if on else ""
    if place and not await _collection_live(cfg.org, place):
        await _unavailable(cfg, repo, was, result)
        return
    target = head if on else ""
    digest = options.digest(_entry_rules(cfg))
    leaving = _leaving(was, place, rid)
    # The pairs of `leaving` this pass leaves alone: the trunk's pass writes there.
    waiting: frozenset[tuple[str, str]] = frozenset()
    if leaving and trunk_cfg is not None and not trunk:
        leaving, waiting = await _beside_the_trunk(trunk_cfg, repo, leaving)
    settled = (
        (was.head, was.digest, was.repo_id, was.namespace) == (target, digest, rid, place)
        and not was.unavailable
        and (was.dated or not on)
    )
    to_leave = tuple(pair for pair in leaving if pair not in waiting)
    if settled and not to_leave and leaving == was.leaving and not was.holds_version:
        return
    # Read before any retirement: a hold released after one kept a document moves it.
    holds = await legal_holds.holds_version(
        cfg.org, [cfg.namespace, *([place] if place else []), *(ns for ns, _ in to_leave)]
    )
    if settled and was.holds_version and holds == was.holds_version:
        return  # a hold keeps what the last comparison could not retire
    unnamed = not place and was.repo_id is not None and was.repo_id != rid
    if unnamed or place != was.namespace or leaving != was.leaving:
        # The documents are about to be under two ids or in two namespaces: the row
        # names where they may be, and meets no short cut, until a pass ends, so
        # neither a cut pass nor a target set back leaves a document behind.
        pass_context.check_stop()  # a stopped pass or a lost lease writes nothing
        moving = dataclasses.replace(
            was,
            head="" if place else was.head,
            repo_id=None if unnamed else was.repo_id,
            holds_version=0,
            namespace=place,
            leaving=leaving,
            unavailable="",
        )
        await repo.set_state(
            cfg.org, cfg.namespace, docs.HEAD_KEY, moving.head, detail=moving.detail()
        )
    keeps = _Keeps(result)
    # The former collections are emptied before the target is written: an org at its
    # documents limit then still moves its documents, one pass without them at most.
    left = await _leave_all(cfg, to_leave, budget, keeps)
    remaining = None if left is None else tuple(sorted({*left, *waiting}))
    comparison = _Comparison(cfg, rid, options, head, place or cfg.namespace, was.dated)
    counts = (
        await _bring_over(comparison, budget, keeps, on=on, renamed=was.repo_id != rid)
        if remaining is not None
        else None
    )
    # Recorded for a cut comparison too, and before the head row, which names the version
    # of the holds that kept them.
    await keeps.record(cfg)
    if remaining is None or counts is None:
        return
    for namespace, prefix in _scopes(cfg, rid, place, to_leave):
        if await address_copies.owed(cfg.org, namespace, prefix, ACTOR):
            # A page read now would miss the commit that waits, under whichever id it
            # was written: the head stays, and the next pass compares again.
            return
    if keeps.unread:
        return  # a retirement kept with the holds unread: the head stays, as above
    kept, written, left_out, retired = counts
    now = docs.Brought(
        head=target,
        count=kept + written,
        left_out=left_out,
        digest=digest,
        repo_id=rid,
        holds_version=max(holds, 1) if keeps.held() else 0,
        namespace=place,
        leaving=remaining,
        dated=on,
    )
    await repo.set_state(cfg.org, cfg.namespace, docs.HEAD_KEY, now.head, detail=now.detail())
    logger.info(
        "code_ingest: documents of %s at %s in %s: %d written, %d retired, %d unchanged, "
        "%d left out, %d collections still left",
        cfg.label,
        target[:12] or "off",
        place or cfg.namespace,
        written,
        retired,
        kept,
        left_out,
        len(remaining),
    )


async def _unavailable(cfg: Any, repo: Any, was: docs.Brought, result: CodeIngestResult) -> None:
    """The option names a collection that takes no documents now (deleted, inactive, a
    person's own): the leg writes and retires nothing, and the head row says why until a
    pass finds the collection again."""
    result.errors.append(f"{cfg.namespace}:documents {docs.COLLECTION_UNAVAILABLE}")
    logger.info("code_ingest: documents of %s: %s", cfg.label, docs.COLLECTION_UNAVAILABLE)
    if was.unavailable:
        return
    pass_context.check_stop()  # a stopped pass or a lost lease writes nothing
    now = dataclasses.replace(was, unavailable=docs.COLLECTION_UNAVAILABLE)
    await repo.set_state(cfg.org, cfg.namespace, docs.HEAD_KEY, now.head, detail=now.detail())


def _scopes(
    cfg: Any, rid: str, place: str, leaving: Sequence[tuple[str, str]]
) -> list[tuple[str, str]]:
    """(namespace, address prefix) of each range the comparison read: the trunk's every
    leg address, the collection's addresses under `rid`, and each former collection's
    under the id it was left under."""
    scopes = [(cfg.namespace, docs.ADDRESS_ROOT)]
    if place:
        scopes.append((place, docs.address_prefix(rid)))
    scopes.extend((namespace, docs.address_prefix(old)) for namespace, old in leaving)
    return scopes


async def _leave_all(
    cfg: Any, leaving: Sequence[tuple[str, str]], budget: PassBudget, keeps: _Keeps
) -> tuple[tuple[str, str], ...] | None:
    """Retire the leg's documents of each former collection: the pairs that still hold
    one the leg could not retire (a legal hold, another revision); None when the budget
    ended first, with the cut recorded."""
    remaining: list[tuple[str, str]] = []
    for namespace, old in leaving:
        stayed = keeps.stayed
        if not await _leave(cfg, namespace, old, budget, keeps):
            return None
        if keeps.stayed > stayed:
            remaining.append((namespace, old))
    return tuple(remaining)


async def _leave(cfg: Any, namespace: str, old: str, budget: PassBudget, keeps: _Keeps) -> bool:
    """Retire the leg's documents of `namespace` under the id `old`, read in keyset pages:
    another repository's documents there have another prefix, and another writer's are
    never read. False when the budget ended first, with the cut recorded."""
    prefix = docs.address_prefix(old)
    done = read = 0
    after = ""
    while not budget.exhausted():
        uris = await address_copies.outside(
            cfg.org, namespace, prefix, "", ACTOR, after, COPIES_PAGE
        )
        read += len(uris)
        for uri in uris:
            if budget.exhausted():
                keeps.result.cut(f"{cfg.namespace}:documents@leave {done}/{read}", cfg=cfg)
                return False
            await _retire(cfg, namespace, uri, keeps)
            done += 1
        if len(uris) < COPIES_PAGE:
            return True
        after = uris[-1]
    keeps.result.cut(f"{cfg.namespace}:documents@leave {done}/{read}", cfg=cfg)
    return False


async def _bring_over(
    comparison: _Comparison, budget: PassBudget, keeps: _Keeps, *, on: bool, renamed: bool
) -> tuple[int, int, int, int] | None:
    """Compare the files the option selects at the head (none when not `on`) with the
    stored documents of the comparison's namespace, write the changed ones and retire the
    rest: (documents current, files written, paths left out, documents retired); None
    when the budget ended first, with the cut recorded on `keeps.result`. `renamed`: the
    entry's id is not the one the head row names."""
    cfg, rid, namespace = comparison.cfg, comparison.rid, comparison.namespace
    in_collection = namespace != cfg.namespace
    wanted: dict[str, str] = {}
    left_out = 0
    if on:
        bound = await _documents_bound()
        if bound is None:
            # Nothing is selected, compared or retired, and the head stays: the next pass
            # compares again.
            keeps.result.cut(f"{cfg.namespace}:documents@fleet unread", cfg=cfg)
            return None
        wanted, left_out = await _selection(cfg, comparison.head, comparison.options.paths, bound)
    # An entry with no id has no prefix of its own to compare.
    compared = await _compare(comparison, wanted, budget) if rid else (0, {}, [], {})
    if compared is None:
        keeps.result.cut(f"{cfg.namespace}:documents", cfg=cfg)
        return None
    kept, changed, gone, created = compared
    retired = 0
    for done, uri in enumerate(gone):
        if budget.exhausted():
            keeps.result.cut(f"{cfg.namespace}:documents@retire {done}/{len(gone)}", cfg=cfg)
            return None
        retired += await _retire(cfg, namespace, uri, keeps)
    if in_collection:
        # Every document the leg wrote in the trunk goes, whatever its id, before the
        # collection is written.
        former = await _retire_former(cfg, "", budget, keeps)
        if former is None:
            return None
        retired += former
    # The row names the entry's id only once a pass ended: from then on a file has its
    # document under that id or is a new one, so nothing it writes replaces another.
    moved = (
        await _moved(cfg, rid, changed, budget) if changed and renamed and not in_collection else {}
    )
    if moved is None:
        keeps.result.cut(f"{cfg.namespace}:documents", cfg=cfg)
        return None
    brought = await _bring(comparison, changed, created, moved, budget, keeps)
    if brought is None:
        return None
    written, replaced = brought
    if in_collection:
        return kept, written, left_out, retired + replaced
    former = await _retire_former(cfg, rid, budget, keeps)
    if former is None:
        return None
    return kept, written, left_out, retired + replaced + former


async def _moved(
    cfg: Any, rid: str, changed: Mapping[str, str], budget: PassBudget
) -> dict[str, list[str]] | None:
    """The documents of the trunk a file of `changed` replaces when it is written there
    under `rid`: path -> the addresses of the leg's live documents of that path under
    another id that no legal hold covers and no erasure waits on. The addresses are read
    in keyset pages, and the namespace's holds and waiting erasures once for each page
    that holds an address of such a file; with either unread no file replaces a
    document. None when the budget ended before the last page."""
    keep = docs.address_prefix(rid)
    moved: dict[str, list[str]] = {}
    after = ""
    while True:
        if budget.exhausted():
            return None
        uris = await address_copies.outside(
            cfg.org, cfg.namespace, docs.ADDRESS_ROOT, keep, ACTOR, after, COPIES_PAGE
        )
        if ours := [uri for uri in uris if docs.path_of(uri) in changed]:
            for uri in await address_copies.unheld(cfg.org, cfg.namespace, ours):
                moved.setdefault(docs.path_of(uri), []).append(uri)
        if len(uris) < COPIES_PAGE:
            return moved
        after = uris[-1]


async def _bring(
    comparison: _Comparison,
    changed: Mapping[str, str],
    created: Mapping[str, str],
    moved: Mapping[str, Sequence[str]],
    budget: PassBudget,
    keeps: _Keeps,
) -> tuple[int, int] | None:
    """Write each file of `changed` (path -> blob id) in the comparison's namespace, and
    right after a file's write retire the documents `moved` names for its path, the ones
    it replaces: (how many files have their document, how many documents were retired);
    None when the budget ended first, with the cut recorded. A file keeps the creation
    date `created` names for it, else takes the commit that added it, read for
    `DATES_PAGE` files at a time. A file whose write stored nothing retires nothing here.
    Once one of these retirements kept its document, the holds and the waiting erasures
    are read again for each later file before its write."""
    cfg, namespace = comparison.cfg, comparison.namespace
    written = retired = 0
    kept = False
    paths = list(changed)
    added: dict[str, gitrepo.CommitRef] = {}
    for i, path in enumerate(paths):
        if budget.exhausted():
            keeps.result.cut(f"{cfg.namespace}:documents@{i}/{len(paths)}", cfg=cfg)
            return None
        if i % DATES_PAGE == 0 and (
            undated := [p for p in paths[i : i + DATES_PAGE] if p not in created]
        ):
            added = await gitrepo.first_commits(cfg.git_dir, comparison.head, undated)
        former = moved.get(path, ())
        if kept and former:
            # A file whose former document is held by now is a new document: the pass
            # ends above what the org held by at most one document for each hold
            # placed between a file's hold read and its retirement.
            former = await address_copies.unheld(cfg.org, namespace, former)
        date = created.get(path) or _date(added.get(path))
        if await _write(comparison, path, changed[path], date, former=former, keeps=keeps):
            written += 1
            for uri in former:
                gone = await _retire(cfg, namespace, uri, keeps)
                retired += gone
                kept = kept or not gone
    return written, retired


def _date(commit: gitrepo.CommitRef | None) -> str:
    """A commit's time as a document's creation date; '' for none, or for a time no
    document stores (the epoch)."""
    if commit is None:
        return ""
    return source_fields.stored_created(datetime.fromtimestamp(commit.time, UTC).isoformat()) or ""


async def _retire_former(cfg: Any, rid: str, budget: PassBudget, keeps: _Keeps) -> int | None:
    """Retire the leg's documents of the trunk at a `repo-doc:` address whose id is not
    `rid`, read in keyset pages: the ones written under an id the entry no longer holds,
    and every one of them for '' (an entry with no id, or documents written into a
    collection). How many it retired; None when the budget ended first, with the cut
    recorded."""
    keep = docs.address_prefix(rid) if rid else ""
    retired = done = read = 0
    after = ""
    while not budget.exhausted():
        uris = await address_copies.outside(
            cfg.org, cfg.namespace, docs.ADDRESS_ROOT, keep, ACTOR, after, COPIES_PAGE
        )
        read += len(uris)
        for uri in uris:
            if budget.exhausted():
                keeps.result.cut(f"{cfg.namespace}:documents@former {done}/{read}", cfg=cfg)
                return None
            retired += await _retire(cfg, cfg.namespace, uri, keeps)
            done += 1
        if len(uris) < COPIES_PAGE:
            return retired
        after = uris[-1]
    keeps.result.cut(f"{cfg.namespace}:documents@former {done}/{read}", cfg=cfg)
    return None


async def _compare(
    comparison: _Comparison, wanted: dict[str, str], budget: PassBudget
) -> tuple[int, dict[str, str], list[str], dict[str, str]] | None:
    """The stored documents of the comparison's namespace under the repository's prefix
    against `wanted` (path -> blob id), read in keyset pages: (how many of the leg's
    documents are current, the paths to write with their blob ids in path order, the
    addresses of the leg's documents to retire, the creation date each stored document to
    rewrite holds); None when the budget ended before the last page. A document another
    writer holds is in none of them."""
    prefix = docs.address_prefix(comparison.rid)
    missing = dict(wanted)
    stale: dict[str, str] = {}
    created: dict[str, str] = {}
    gone: list[str] = []
    kept = 0
    after = ""
    while True:
        if budget.exhausted():
            return None
        copies = await address_copies.page(
            comparison.cfg.org, comparison.namespace, prefix, after, COPIES_PAGE
        )
        for copy in copies:
            path = copy.source_uri[len(prefix) :]
            blob = missing.pop(path, None)
            if copy.actor != ACTOR:
                continue
            if blob is None:
                gone.append(copy.source_uri)
            elif comparison.current(
                path,
                blob,
                revision=copy.revision,
                link=copy.link,
                commit=copy.commit,
                created=copy.created,
                path_segments=copy.path_segments,
            ):
                kept += 1
            else:
                stale[path] = blob
                if copy.created:
                    created[path] = copy.created
        if len(copies) < COPIES_PAGE:
            break
        after = copies[-1].source_uri
    changed = {**missing, **stale}
    return kept, {path: changed[path] for path in sorted(changed)}, gone, created


def _replaced(found: Mapping[str, Any], former: Sequence[str]) -> Any | None:
    """The document whose settings a file written under a new id keeps, of the rows
    `found` at `former`: the leg's own that holds a protection, else the one written
    last; of several protected ones, the one written last. None when the leg holds
    none of them by now."""
    ours = [found[uri] for uri in former if uri in found and found[uri].actor == ACTOR]
    return max(ours, key=lambda doc: (bool(doc.protected_by), doc.version), default=None)


async def _retire(cfg: Any, namespace: str, uri: str, keeps: _Keeps) -> bool:
    """Retire the document at `uri` in `namespace` when it is still the leg's, at the
    revision read here, with the audit row the transport would have written for
    `knowledge.delete`. A document at another revision is kept, as one a legal hold
    covers is, whose retirement `keeps` counts and records: the leg's one removal
    record, as a retirement writes none."""
    doc = await address_copies.held(cfg.org, namespace, uri)
    if doc is None or doc.actor != ACTOR:
        return False
    pass_context.check_stop()  # a stopped pass or a lost lease writes nothing
    request = KnowledgeDeleteInput(
        org=cfg.org,
        namespace=namespace,
        source_uri=uri,
        # No value names a live document at revision 0, which no write numbered.
        expected_revision=doc.revision or None,
    )
    try:
        with _as_pipeline():
            out = await writes.handle_knowledge_delete(
                request, review_route="internal:repo-documents"
            )
        if out.conflict:  # kept; a later pass retires it if it is still the leg's
            logger.info("repo document %s kept: at another revision than the one read", uri)
            keeps.stayed += 1
            return False
        deleted = out.deleted
    except PublicationPending:  # the delete is committed; the delivery worker publishes it
        deleted = True
    except LegalHoldError:  # kept and recorded; a later pass retires it once free
        keeps.hold(namespace, uri)
        keeps.stayed += 1
        logger.info("repo document %s kept: legal hold", uri)
        return False
    except HoldsUnreadableError:  # kept, with no hold numbers to record
        keeps.unread = True
        keeps.stayed += 1
        logger.info("repo document %s kept: holds unread", uri)
        return False
    if deleted:
        await audit.emit(
            "knowledge.delete",
            org=cfg.org,
            namespace=namespace,
            actor=ACTOR,
            subject={"source_uri": uri},
        )
    return deleted


async def _write(
    comparison: _Comparison,
    path: str,
    blob: str,
    created: str,
    *,
    former: Sequence[str],
    keeps: _Keeps,
) -> int:
    """Write the file at `path` as its document in the comparison's namespace, with its
    creation date `created` ('' for none found); 1 when the leg's document of it is
    current afterwards, 0 when the address is another writer's or the file is not a
    document (larger than a source's file bound, empty, or refused by the document
    store). `former`: the addresses of the documents the file replaces, which the caller
    retires right after: the write is admitted whatever the org holds, and at an address
    that holds no live document it stores the settings of one of them (`_replaced`).
    They are read with the file's own address, in one statement."""
    cfg, rid, options, head = comparison.cfg, comparison.rid, comparison.options, comparison.head
    namespace = comparison.namespace
    uri = docs.address(rid, path)
    found = await address_copies.held_at(cfg.org, namespace, [uri, *former])
    doc = found.get(uri)
    if doc is not None:
        if doc.actor != ACTOR:
            return 0  # another writer took the address since the page was read
        if comparison.current(path, blob, **_stored(doc)):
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
            await _retire(cfg, namespace, uri, keeps)
        return 0
    last = await gitrepo.last_commit(cfg.git_dir, head, path)
    segments = options.path_tag_segments
    rules = options.link_rules
    # Facets name the directories under the strip prefix when the path is under it.
    root = rules.strip_prefix if path.startswith(rules.strip_prefix) else ""
    metadata = {
        "source_kind": "repo_file",
        "source_revision": blob,
        "repo_path": path,
        "repo_commit": head,
        # the commit that last changed the file and its author: a mark this revision
        # closes records them
        "repo_commit_changed": last.sha if last else "",
        "repo_commit_author": last.author if last else "",
        "media_type": docs.MEDIA_TYPE,
    }
    if created:
        metadata[source_fields.CREATED_KEY] = created
    if segments:
        metadata[docs.PATH_SEGMENTS_KEY] = str(segments)
    # The set's card tags beside its own, the path facets among them.
    tags, metadata = card_tags.stamp(
        await catalog_tags.wanted_for_repository(cfg.org, namespace, rid),
        [docs.KIND_TAG, f"repo:{rid}", *card_tags.path_facets(path, root, segments)],
        uri=uri,
        metadata=metadata,
    )
    request = KnowledgeUpsertInput(
        org=cfg.org,
        namespace=namespace,
        source_uri=uri,
        content=text,
        title=docs.title_of(path, text),
        description=convert.description_of(text),
        tags=tags,
        metadata=metadata,
        source_link=docs.link(
            options.link_template, branch=cfg.git_branch, path=path, commit=head, rules=rules
        ),
        source_modified_at=(
            datetime.fromtimestamp(last.time, UTC).isoformat() if last is not None else None
        ),
        source_class="imported",
    )
    pass_context.check_stop()  # a stopped pass or a lost lease writes nothing
    try:
        with (
            _as_pipeline(),
            org_quota.retiring(1 if former else 0),
            contextlib.suppress(PublicationPending),
        ):
            # No caller reads the answer, so the write runs no duplicate read.
            await writes.handle_knowledge_upsert(
                request,
                duplicate_hints=False,
                review_route="internal:repo-documents",
                # A live document at the address keeps its own settings.
                moved_from=_replaced(found, former) if doc is None else None,
            )
    except ValidationError as e:
        logger.warning("code_ingest: %s of %s is not stored as a document: %s", path, cfg.label, e)
        return 0
    return 1
