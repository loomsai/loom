"""The edits that bring memories up to renames their links followed: listed for
namespace.validate (`planned`), and applied by the link pass (`revise`).

A link in state `moved` is at its code, and its memory's text may still name the old
definition or path. This reads such a memory, its links and the index at the head, and
plans its edits (`server.memory.domain.code_rename`): the old and new token with their
positions and the hash to apply them against, or the one reason none is offered. A
memory whose text names nothing old is not listed.

The link pass applies a plan's edits as one revision (memory.update_by_id's write, on
the planned text's hash and `files`) where the memory is held in the repository's own
code namespace, nobody stands behind the text as it is and no other branch may still
have the old name (`_revisable`), and the write lets it change that memory alone
(`update.revise_as_pipeline`). Its own revision also names where a definition is whose
text changed as it was renamed or moved: the pass keeps that link under the revised
text (`_relinked`), so the memory still reads `changed`. Every other memory keeps its
text, and a principal applies its listed edits with memory.update and `if_match_sha256`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from fastapi import HTTPException

from server.code.app import memory_links as code
from server.code.app.anchor_follow import baseline_source
from server.code.app.anchor_reads import RepoReads
from server.code.domain.anchor import Definition, bare_name, code_spans, mentions
from server.code.domain.anchor_rows import Former
from server.code.domain.declaration import fingerprint_version
from server.code.domain.index.repos import configured_repos, derived_once, repo_for_namespace
from server.core.errors import LoomServerError
from server.core.hashing import served_content_sha256
from server.core.pg_lease import PublicationPending
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.llm import customer
from server.memory.app import code_link_pass as link_pass
from server.memory.app import code_link_reads, code_links
from server.memory.app.code_unlinked import SCANNED
from server.memory.domain import code_change, code_rename, review_policy
from server.memory.domain.provenance import pipeline_actor
from server.memory.domain.trust import attests, subject_of
from server.memory.store import code_links as store
from server.memory.store.code_links import LinkRow
from server.memory.store.key_write_lock import KeyBusy
from server.workers import pass_context

log = logging.getLogger(__name__)

# What `planned` counts a memory under when it offers edits; else under its reason.
OFFERED = "edits"
# Who the audit row of a revision `revise` makes names. The version stays its writer's.
ACTOR = "process:code_rename"
# The statuses memory.update_by_id's write refuses a revision with: the memory moved
# since it was planned, expired, is locked, was pinned, attested or retired since it was
# read, or the new value is refused or is close to another memory's. Its text stays.
# A key another write holds (`KeyBusy`, a 409 too) refuses nothing of the memory.
_REFUSED = (404, 409, 422, 423)

# A memory to plan: its head and the links made from it as it is now.
_Linked = tuple[dict[str, Any], list[LinkRow]]
# What the index says of one repository: its definitions under their bare names, and
# the old paths its head no longer has.
_Index = tuple[dict[str, list[Definition]], set[str]]


async def planned(
    org: str, namespace: str, keys: Sequence[str] | None = None
) -> list[dict[str, Any]]:
    """One row per served memory of the namespace (under `keys` when given) that holds
    a `moved` link into a repository the caller may read and whose text names an old
    name or path, the newest checked first, of the `SCANNED` newest: its memory_key and
    memory_id, and either its `edits` (each a `start`, `end`, `old` and `new` over the
    text) with the `content_sha256` they are of, or the `reason` it gets none
    (`code_rename.REASONS` but `UNNAMED`). A high-sensitivity memory is not read: an
    edit quotes its text."""
    moved = await code_link_reads.stale_links(
        org, namespace, keys, limit=SCANNED, states=("moved",)
    )
    if not moved:
        return []
    ids = [str(a["memory_id"]) for a in moved]
    readable = {str(a["code_namespace"]) for a in moved}
    heads, rows = await asyncio.gather(store.memory_heads(org, ids), store.for_memories(org, ids))
    by_memory: dict[str, list[LinkRow]] = defaultdict(list)
    for a in rows:
        if a["code_namespace"] in readable:
            by_memory[a["memory_id"]].append(a)
    read = {str(h["mid"]): h for h in heads if _quotable(h)}
    memories: list[_Linked] = []
    with derived_once():  # each memory is asked for its trunk
        for mid in ids:
            links = code_link_reads.current(org, read[mid], by_memory[mid]) if mid in read else []
            if any(a["state"] == "moved" for a in links):
                memories.append((read[mid], links))
    # planning is CPU work: off the loop
    return await asyncio.to_thread(_rows, memories, await _index(org, memories))


async def revise(
    org: str,
    head: dict[str, Any],
    links: Sequence[LinkRow],
    files: RepoReads,
    result: link_pass.PassResult,
) -> bool:
    """Bring the text of memory `head` up to the renames its `links` followed, with
    their code as it was (`moved`) or changed, when its plan offers edits and it is
    `_revisable`: one revision through memory.update_by_id's write, over the text and
    the `files` the edits were planned for, with the `files` the plan swaps. Its links
    are made from the revised text before the write (`_relinked`, over the pass's
    `files`), those to definitions whose text changed kept as they were, and written
    once the text is committed. True when the text was written. So is a text whose
    publication is still pending (`PublicationPending`), and one whose write failed in
    a step after its commit: the head is read back (`_committed`), its links are
    written and the failure is noted on the worker's pass. Past the commit only that
    read and the insert of the link rows can fail and leave the links to the queue.
    The write is the reviser's own in the audit log (`ACTOR`), and the model calls it
    makes (the embedding) are for the memory's writer. A revision the write refuses
    (`_REFUSED`) keeps the text, and so does one the namespace's review rule refuses,
    counted once under `review_required` in `result`. Any other failure that leaves the
    text as it was raises, so its memory stays due: a file the memory names that does not parse
    (`code.ParseFailed`), a model call held for the writer (`customer.HOLDS`), a key
    whose lock another write kept (`KeyBusy`)."""
    from server.memory.app import update

    current = code_link_reads.current(org, head, list(links))
    followed = any(a["state"] in ("moved", "changed") for a in current)
    if not followed or not _revisable(org, head, current):
        return False
    text = link_pass.claim_of(head["value"])
    if text is None:
        return False
    memory: _Linked = (head, current)
    # planning is CPU work: off the loop
    plan = await asyncio.to_thread(_plan, memory, await _index(org, [memory]), keeps_links=True)
    if not plan.edits:
        return False
    revised = code_rename.revised(text, plan.edits)
    read = [str(f) for f in head.get("files") or []]
    as_revised = head | {
        "value": json.dumps(revised),
        "sha": served_content_sha256(revised),
        "files": read if plan.files is None else list(plan.files),
    }
    rows = await _relinked(org, as_revised, current, files)
    namespace, writer = str(head["namespace"]), subject_of(str(head.get("actor") or ""))
    attribution = customer.for_org(
        org, namespace=namespace, subject=writer, user_id=str(head.get("user_id") or "")
    )
    try:
        with attribution, pipeline_actor(ACTOR):
            out = await update.revise_as_pipeline(
                org,
                namespace,
                str(head["mid"]),
                revised,
                if_match_sha256=plan.sha256,
                if_match_files=read,
                files=plan.files,
            )
        written = out.updated
    except PublicationPending:
        written = True  # committed: the delivery worker publishes its rows
    except Exception as e:  # a text committed before the failure is linked all the same
        if _refused(e):
            if review_policy.refused(e):
                result.review_required += 1
            return False
        if not await _committed(org, as_revised, current[0]["code_namespace"]):
            raise
        # left to the queue, the link whose code changed would read `fresh`
        log.warning(
            "memory links: revision of %s/%s failed past its commit: %s", org, head["mid"], e
        )
        pass_context.note_failure(e, "revise")
        written = True
    if written:
        await store.insert(rows)
    return written


def _refused(e: Exception) -> bool:
    """The write refused the revision (`_REFUSED`, or the namespace's review rule), and
    not for a key another write holds."""
    if isinstance(e, KeyBusy) or not isinstance(e, (HTTPException, LoomServerError)):
        return False
    return e.status_code in _REFUSED or review_policy.refused(e)


async def _committed(org: str, revised: dict[str, Any], cns: str) -> bool:
    """Whether the memory's head, read from its authority, is `revised` (the planned
    revision as `_relinked` hashed it for `cns`): the write committed its text and
    `files`, whichever of its later steps failed."""
    import server.memory.store as memory_repo

    head = await memory_repo.get_by_id(
        str(revised["mid"]),
        org=org,
        namespace=str(revised["namespace"]),
        fresh=True,
        strong=True,
        scope=WHOLE_NAMESPACE,
    )
    if head is None:
        return False
    inputs = code_link_reads.memory_inputs(code_link_reads.head_of(head), cns)
    return inputs == str(revised["inputs"])


async def _relinked(
    org: str, revised: dict[str, Any], links: Sequence[LinkRow], files: RepoReads
) -> list[LinkRow]:
    """The link rows of `revised` (the memory as the planned revision leaves it), made
    from its text as the linker makes them after any write, so the queue finds it
    linked as it is: its links, and the tombstones of those it no longer names. A link
    to a definition whose text changed is not made again, which would read `fresh`
    against the code as it is now: it is written under the revised text with the
    baseline, state and `changed_since` it had (`_under_revised_text`). `links` are
    those made from the memory as it is stored. Raises `code.ParseFailed` when the
    memory names a file that does not parse: what it links to is not known.

    The linker reads the index's head again, and the index may have moved it past the
    head the pass rechecked `links` at. A `changed` definition renamed again in between
    is not where its link says: that link is dropped, and the one made at the new place
    reads `fresh`."""
    cns = links[0]["code_namespace"]
    revised["inputs"] = code_link_reads.memory_inputs(revised, cns)
    made, gone, unparsed = await code_links.link_each(
        org, cns, [revised], {str(revised["mid"]): list(links)}, files
    )
    if unparsed:
        raise code.ParseFailed(unparsed[0][1], "did not parse")
    kept = {
        (a["path"], a["qualified_name"]): _under_revised_text(a, revised["inputs"])
        for a in links
        if a["state"] == "changed" and a["qualified_name"]
    }
    rows = [kept.get((r["path"], r["qualified_name"]), r) for r in made]
    return rows + store.tombstones(gone)


def _under_revised_text(link: LinkRow, inputs: str) -> LinkRow:
    """`link`, to a definition whose text changed, under the inputs of its memory's
    revised text. One that sat elsewhere than the old text said names where it is as
    what the text was written against (`code_change.written_as`), with the baseline it
    has there: the text says that place now. A judgement of the old text is dropped,
    and its link is due for the revised claim, as after a re-hash."""
    judged = bool(link["judged_hash"] or link["suggestion"])
    named: dict[str, Any] = {
        "suggestion": "",
        "judged_hash": "",
        "policy_due": int(bool(link["policy_due"]) or judged),
    }
    if code_change.relocation(link):
        commit, path, name = baseline_source(link)
        here = Former(
            path=link["path"],
            name=link["qualified_name"],
            hash=link["body_hash"],
            baseline_commit=commit,
            baseline_path=path,
            baseline_name=name,
        )
        named["former"] = [here]
    return store.link_row(link, follows=link["version"], inputs_hash=inputs, **named)


def _revisable(org: str, head: dict[str, Any], links: Sequence[LinkRow]) -> bool:
    """Loom may revise the memory's text itself: a report may quote it, it is `active`
    (a `conflicted` one is already close to another memory), no person holds it (pinned,
    locked, verified), no principal attested the text as it is (a revision would leave
    the attestation stale), it is held in its repository's own code namespace, and that
    repository is indexed on one branch. A memory of any other namespace is linked by
    its `repo:` tag, which its writer set and which grants nothing: the new name would
    be served to readers who may hold no role on the repository. Another branch may
    still have the old name, and a memory linked again from its revised text keeps no
    link to it. The write checks the hold and the status again on the head it reads
    under the key's lock (`update.revise_as_pipeline`)."""
    attested = attests(head.get("verified_by"), head.get("verified_sha256"), head.get("sha"))
    active = _quotable(head) and head["status"] == "active"
    if not active or code_change.held(head) or attested:
        return False
    cns = links[0]["code_namespace"]
    if code.trunk_namespace(org, str(head["namespace"])) != cns:
        return False
    cfg = repo_for_namespace(org, cns)
    return cfg is not None and not any(
        c.org == org and c.repo == cfg.repo and c.namespace != cns for c in configured_repos()
    )


async def _index(org: str, memories: Sequence[_Linked]) -> dict[str, _Index]:
    """What the plans of `memories` read of each repository's index."""
    # reading names is CPU work: off the loop
    wanted = await asyncio.to_thread(_wanted, memories)
    index: dict[str, _Index] = {}
    for cns, (names, paths) in wanted.items():
        by_name: dict[str, list[Definition]] = defaultdict(list)
        for d in await code.candidates(org, cns, names=sorted(names)):
            by_name[d.name].append(d)
        live = await code.live_paths(org, cns, sorted(paths))
        index[cns] = by_name, {p for p in paths if live.get(p) != p}
    return index


def _quotable(head: dict[str, Any]) -> bool:
    """A served memory whose text a report may quote."""
    return (
        head["status"] in code_link_reads.SERVED
        and head.get("tombstoned_at") is None
        and head.get("sensitivity") != "high"
    )


def _wanted(memories: Sequence[_Linked]) -> dict[str, tuple[set[str], set[str]]]:
    """Code namespace -> what a plan reads of its index: the bare names its memories
    mention, write as code (however short: `mentions` drops a bare name under four
    characters) or are linked to, and the paths their links were written against."""
    out: dict[str, tuple[set[str], set[str]]] = defaultdict(lambda: (set(), set()))
    for head, links in memories:
        names, paths = out[links[0]["code_namespace"]]
        text = link_pass.claim_of(head["value"]) or ""
        names.update(bare_name(m.name) for m in mentions(text, cap=len(text)))
        names.update(bare_name(s.name) for s in code_spans(text)[0])
        for a in links:
            was_path, was_name = code_rename.written_as(a)
            names.update(bare_name(n) for n in (was_name, a["qualified_name"]) if n)
            paths.add(was_path)
    return out


def _plan(
    memory: _Linked, index: dict[str, _Index], *, keeps_links: bool = False
) -> code_rename.Plan:
    """The plan of `memory`: a principal's, or with `keeps_links` the link pass's own."""
    head, links = memory
    by_name, gone = index[links[0]["code_namespace"]]
    text = link_pass.claim_of(head["value"])
    return code_rename.plan(
        text, head, links, by_name, gone=gone, rules=fingerprint_version(), keeps_links=keeps_links
    )


def _rows(memories: Sequence[_Linked], index: dict[str, _Index]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for head, links in memories:
        plan = _plan((head, links), index)
        if plan.reason == code_rename.UNNAMED:
            continue  # its text holds as it is
        row: dict[str, Any] = {"memory_key": str(head["memory_key"]), "memory_id": str(head["mid"])}
        if plan.reason:
            row["reason"] = plan.reason
        else:
            row["edits"] = [e._asdict() for e in plan.edits]
            row["content_sha256"] = plan.sha256
        out.append(row)
    return out
