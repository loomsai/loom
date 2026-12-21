"""Which of a memory's code links are current, and the links served on reads: a memory's
`code` on memory.get, a search hit's `code_state` and `code_moved`, the stale links
namespace.validate lists. The worker that makes and follows the links is
`server.memory.app.code_links`."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, cast

from server.code.app import memory_links as code
from server.code.app.anchor_follow import unparsed_cursor
from server.code.domain.index.remote import entry_tag
from server.code.domain.index.repos import RegistryUnread, configured_repos, derived_once
from server.core.ch import sequential_reads
from server.core.hashing import hash_text
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_crud import CodeLink
from server.memory.domain import code_change
from server.memory.domain.files import names_file
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.store import code_links as store
from server.memory.store.code_links import LinkRow
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

SERVED = ("active", "conflicted")


def code_namespace_for(org: str, namespace: str, tags: list[str]) -> str:
    """The trunk code namespace a memory's links live in: its own namespace's repository
    when it is written in a code namespace, else the one its `repo:` tag names."""
    return code.trunk_namespace(org, namespace) or code.namespace_for_tags(org, tags)


def inputs_hash(sha: str, files: list[str], cns: str, user_id: str) -> str:
    """Everything a memory's links are made from: its text, files, repository, user
    (`store.inputs_hash_sql` reads the same in SQL)."""
    key = [sha, *sorted(files), cns, user_id]
    return hashlib.sha256("\0".join(key).encode()).hexdigest()


def memory_inputs(memory: dict[str, Any], cns: str) -> str:
    files = [str(f) for f in memory.get("files") or []]
    return inputs_hash(str(memory.get("sha") or ""), files, cns, str(memory.get("user_id") or ""))


def current(org: str, memory: dict[str, Any], links: list[LinkRow]) -> list[LinkRow]:
    """The links made from `memory` as it is now: one made for an older value, files,
    repository or user is about something else until relinking replaces it. A suggested
    correction is served only for the code it was judged against, and never on a memory a
    person holds, whenever the hold landed."""
    want = inputs_now(org, memory)
    held = code_change.held(memory)
    return [
        a if a["suggestion"] and not held and _judged_here(a) else {**a, "suggestion": ""}
        for a in links
        if a["inputs_hash"] == want
    ]


def inputs_now(org: str, memory: dict[str, Any]) -> str:
    """The inputs hash a link made from `memory` as it is now carries."""
    tags = [str(t) for t in memory.get("tags") or []]
    return memory_inputs(memory, code_namespace_for(org, str(memory["namespace"]), tags))


def _judged_here(link: LinkRow) -> bool:
    """The suggestion was judged against the code the link last saw, and that code is all
    it covers: a method its renamed class carried may behave differently at the same text."""
    if link["carried"]:
        return False
    return bool(link["judged_hash"]) and link["judged_hash"] == link["checked_hash"]


async def current_links(org: str, links: list[LinkRow]) -> list[LinkRow]:
    """The links among `links` that `current` keeps for their stored memory."""
    by_mid: dict[str, list[LinkRow]] = defaultdict(list)
    for a in links:
        by_mid[a["memory_id"]].append(a)
    # The links handed in name their memories. The heads only decide which of those
    # links are current and none is served, so they are read whatever the request's scope.
    heads = await store.heads_by_identity(
        org, [store.linked_memory(a) for a in links], scope=WHOLE_NAMESPACE
    )
    with derived_once():  # each memory is asked for its trunk
        return [a for h in heads for a in current(org, h, by_mid.get(str(h["mid"]), []))]


# the states of a link whose code is not what its memory was written against
STALE = ("changed", "unresolved", "missing")


async def stale_links(
    org: str,
    namespace: str,
    keys: Sequence[str] | None = None,
    *,
    limit: int,
    states: Sequence[str] = STALE,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's links in `states` (changed, unresolved and
    missing unless given) into repositories the caller may read, of its served memories
    (those under `keys` when given) as they are now, one per memory, newest check first;
    each with its memory_key, memory_id, code_namespace, path, qualified_name, state,
    changed_since, checked_at and `total`, the number of memories they are of."""
    with derived_once():  # each entry is asked for its trunk, and the gate for each trunk
        trunk = code.trunk_namespace(org, namespace)
        tagged = [] if trunk else _tag_namespaces(org)
        seen = await readable_namespaces(org, {trunk, *(cns for _, cns in tagged)} - {""})
    if not seen:
        return []
    return await store.stale_of_served(
        org,
        namespace,
        list(states),
        memory_keys=keys,
        trunk=trunk,
        tag_namespaces=tagged,
        readable=sorted(seen),
        limit=limit,
    )


def _tag_namespaces(org: str) -> list[tuple[str, str]]:
    """(repo tag, trunk namespace) of the org's repositories, in the order
    `namespace_for_tags` tries them."""
    return [
        (entry_tag(cfg.git_remote, cfg.repo), code.trunk_namespace(org, cfg.namespace))
        for cfg in configured_repos()
        if cfg.org == org
    ]


async def readable_namespaces(org: str, namespaces: set[str]) -> set[str]:
    """The namespaces among `namespaces` the caller may read. One whose grant could not
    be read is left out and noted (`identity: code_links_unverified`), naming no
    namespace."""
    from server.auth.authz import row_reach
    from server.operations.base import Role

    names = sorted(namespaces)
    allowed = await asyncio.gather(*(row_reach(org, ns, Role.VIEWER) for ns in names))
    if None in allowed:
        degradations.partial("identity", "code_links_unverified")
    return {ns for ns, ok in zip(names, allowed, strict=True) if ok}


def guidance_link_state(links: Sequence[LinkRow], readable: set[str]) -> str:
    """Current links only. An observed problem outweighs incomplete coverage."""
    visible = [a for a in links if a["code_namespace"] in readable]
    state = code_change.worst([a["state"] for a in visible])
    if state in code_change.DEMOTED:
        return state
    if not settings.memory_code_links_enabled or len(visible) != len(links):
        return "unknown"
    if not visible or any(not a["complete"] or a["state"] == "pending" for a in visible):
        return "unknown"
    return state or "unknown"


async def _guidance_coverage(org: str, cns: str) -> tuple[str, set[str]]:
    """The head the repository's links were last checked at and the paths still owed a
    recheck."""
    checked = await code.checked_head(org, cns)
    owed = set(await unparsed_cursor(code.MEMORY_CURSOR_NS, org, cns).read()) if checked else set()
    return checked, owed


async def _guidance_indexed_heads(org: str, namespaces: list[str]) -> dict[str, str]:
    if not namespaces:
        return {}
    try:
        return await code.caught_up_heads(org, namespaces)
    except Exception as error:  # noqa: BLE001 — unavailable coverage leaves guidance uncertain
        degradations.partial("use_guidance", "code_state_unknown", error)
        log.debug("Guidance code heads unavailable: %s", type(error).__name__)
        return {}


def _current(a: LinkRow, proof: tuple[str, set[str]], kept: Mapping[tuple[str, str], bool]) -> bool:
    """Whether link `a` is current at the checkpoint: checked there, or covered by a pass
    under the repository lease at a commit in the checkpoint's history (a rewound branch
    drops the rest); a row an older build wrote carries neither, so it waits for a pass."""
    head, owed = proof
    return a["path"] not in owed and (
        a["checked_commit"] == head
        or bool(a["covered"] and kept.get((a["code_namespace"], a["checked_commit"]), False))
    )


# not a setting: git processes at once; the pair cap and deadline bound the rest
_HISTORY_READS = 4
# not a setting: distinct (repository, commit) pairs one request checks; the rest read unknown
_HISTORY_PAIRS = 8
# not a setting: seconds the whole ancestry phase may take; a late answer reads as unknown.
# Search bounds all of guidance at 0.2, so this stays well under it and leaves room to answer.
_HISTORY_DEADLINE = 0.1


async def _on_history(
    org: str, coverage: Mapping[str, Any], links: Sequence[LinkRow]
) -> dict[tuple[str, str], bool]:
    """(repository, commit) -> whether a covered link's commit is in the checkpoint's
    history. At most `_HISTORY_PAIRS` pairs are checked, all under one `_HISTORY_DEADLINE`;
    a pair left out, late or git cannot tell reads False, so it never earns positive
    guidance."""
    pairs = sorted(
        {
            (a["code_namespace"], a["checked_commit"])
            for a in links
            if a["covered"]
            and isinstance(proof := coverage.get(a["code_namespace"]), tuple)
            and a["checked_commit"] != proof[0]
        }
    )
    kept = dict.fromkeys(pairs, False)
    gate = asyncio.Semaphore(_HISTORY_READS)

    async def one(cns: str, commit: str) -> None:
        async with gate:
            try:
                kept[cns, commit] = await code.descends(org, cns, commit, coverage[cns][0])
            except Exception as e:  # noqa: BLE001 — a failed git read must not fail the search
                degradations.partial("use_guidance", "code_state_unknown", e)
                log.debug("Guidance link history unavailable: %s", type(e).__name__)

    try:
        async with asyncio.timeout(_HISTORY_DEADLINE), asyncio.TaskGroup() as group:
            for pair in pairs[:_HISTORY_PAIRS]:
                group.create_task(one(*pair))
    except TimeoutError as late:
        degradations.partial("use_guidance", "code_state_unknown", late)
        log.debug("Guidance link history past its deadline")
    return kept


def guidance_candidates(
    org: str, rows: Sequence[Mapping[str, Any]], states: list[str]
) -> dict[int, tuple[str, str, str, str]]:
    """The rows whose revision can have links, keyed by row index to (memory id, namespace,
    code namespace, inputs hash); a row with no code namespace settles in `states` here."""
    candidates: dict[int, tuple[str, str, str, str]] = {}
    with derived_once():  # each row is asked for its trunk
        for index, row in enumerate(rows):
            if not {"namespace", "tags", "files", "user_id"} <= row.keys():
                continue
            ns = str(row["namespace"])
            tags = [str(tag) for tag in row["tags"] or ()]
            try:
                cns = code_namespace_for(org, ns, tags)
            except RegistryUnread:
                continue
            if not cns:
                if not any(tag.startswith("repo:") for tag in tags):
                    states[index] = "not_applicable"
                continue
            sha = hash_text(row.get("content_sha256"))
            if row.get("memory_id") and is_content_hash(sha):
                files = [str(path) for path in row["files"] or ()]
                inputs = inputs_hash(sha, files, cns, str(row["user_id"]))
                candidates[index] = (str(row["memory_id"]), ns, cns, inputs)
    return candidates


async def guidance_code_states(org: str, rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Classify every readable link made from the evidence in the served memory revision."""
    states = ["unknown"] * len(rows)
    candidates = guidance_candidates(org, rows, states)
    if not candidates:
        return states
    try:
        readable = await readable_namespaces(org, {cns for _, _, cns, _ in candidates.values()})
        mids = sorted({mid for mid, _, cns, _ in candidates.values() if cns in readable})
        if not mids:
            return states
        # The checkpoint is read before the links on one replica's consistency, so a lagging
        # replica cannot show an old link against a newer checkpoint.
        namespaces = sorted(readable)
        with sequential_reads():
            checked = await asyncio.gather(
                *(_guidance_coverage(org, cns) for cns in namespaces), return_exceptions=True
            )
            proofs: dict[str, tuple[str, set[str]]] = {
                cns: proof
                for cns, proof in zip(namespaces, checked, strict=True)
                if isinstance(proof, tuple)
            }
            for unread in checked:
                if isinstance(unread, BaseException):  # its links read unknown
                    degradations.partial("use_guidance", "code_state_unknown", unread)
            links = await store.for_memories(org, mids)
    except Exception as error:  # noqa: BLE001 — unavailable links leave guidance uncertain
        degradations.partial("use_guidance", "code_state_unknown", error)
        log.debug("Guidance code links unavailable: %s", type(error).__name__)
        return states
    by_revision: dict[tuple[str, str, str, str], list[LinkRow]] = defaultdict(list)
    for link in links:
        key = (link["memory_id"], link["namespace"], link["code_namespace"], link["inputs_hash"])
        by_revision[key].append(link)
    states_by_index = {
        index: guidance_link_state(by_revision.get(key, []), readable)
        for index, key in candidates.items()
    }
    # Only a memory that could still earn positive guidance costs a git read: a fresh or
    # moved state, a checkpoint that is the indexed head, and no link owed a recheck.
    served = {
        index: key
        for index, key in candidates.items()
        if states_by_index[index] in {"fresh", "moved"}
        and (proof := proofs.get(key[2])) is not None
        and proof[0]
    }
    with sequential_reads():
        indexed = await _guidance_indexed_heads(org, sorted({key[2] for key in served.values()}))
    eligible = [
        a
        for key in served.values()
        if indexed.get(key[2]) == proofs[key[2]][0]
        and not any(a["path"] in proofs[key[2]][1] for a in by_revision.get(key, []))
        for a in by_revision.get(key, [])
    ]
    kept = await _on_history(org, proofs, eligible)
    if eligible:
        # The index may advance while git answers: confirm the head after the ancestry reads.
        with sequential_reads():
            after = await _guidance_indexed_heads(org, sorted({key[2] for key in served.values()}))
        indexed = {cns: head for cns, head in indexed.items() if after.get(cns) == head}
    for index, key in candidates.items():
        state = states_by_index[index]
        if index not in served:
            if state not in {"fresh", "moved"}:
                states[index] = state
            continue
        proof = proofs[key[2]]
        if indexed.get(key[2]) == proof[0] and all(
            _current(a, proof, kept) for a in by_revision.get(key, [])
        ):
            states[index] = state
    return states


# ---- reads ----------------------------------------------------------------------------


def head_of(row: Any) -> dict[str, Any]:
    """A read's memory row in the head shape `current` and `event_refs.marks` take."""

    def get(name: str, default: Any = "") -> Any:
        return getattr(row, name, None) or default

    return {
        "mid": str(row.memory_id),
        "namespace": get("namespace"),
        "user_id": get("user_id"),
        "tags": list(get("tags", [])),
        "files": list(get("files", [])),
        "sha": get("content_sha256"),
        "status": get("status"),
        "tombstoned_at": get("tombstoned_at", None),
        "pinned": get("pinned", False),
        "lock_mode": get("lock_mode"),
        "lock_until": get("lock_until", None),
        "verified_by": get("verified_by"),
        "verified_sha256": get("verified_sha256"),
        "verified_at": get("verified_at", None),
    }


async def links_of(org: str, memory: dict[str, Any]) -> list[CodeLink]:
    """The code `memory` (a head) is linked to, in repositories the caller may read, for
    a read's `code` field; [] when the links cannot be read."""
    try:
        if not code.code_namespaces():
            return []
        tags = [str(t) for t in memory.get("tags") or []]
        if not code_namespace_for(org, str(memory["namespace"]), tags):
            return []  # no link is made from a memory that names no repository
        rows = current(org, memory, await store.for_memories(org, [str(memory["mid"])]))
        seen = await readable_namespaces(org, {a["code_namespace"] for a in rows})
    except Exception as e:  # noqa: BLE001 — the links are additive to the read
        degradations.partial("memory.get", "code_links_dropped", e)
        log.debug("code links unavailable: %s", e)
        return []
    return [
        served_link(a)
        for a in sorted(rows, key=_by_place)
        if a["state"] != "pending" and a["code_namespace"] in seen
    ]


def _by_place(link: Mapping[str, Any]) -> tuple[str, str]:
    return str(link.get("path") or ""), str(link.get("qualified_name") or "")


def served_link(link: Mapping[str, Any], *, suggestion: bool = True) -> CodeLink:
    """A link row as a read serves it: its lines only where the code was found, and the
    path and symbol the memory was written against when it is now at another
    (`code_change.relocation`)."""
    located = link["state"] in code_change.LOCATED
    was_path, was_symbol = code_change.relocation(link) or ("", "")
    return CodeLink.model_validate(
        {
            "code_namespace": link["code_namespace"],
            "path": link["path"],
            "symbol": link["qualified_name"],
            "start_line": int(link.get("start_line") or 0) if located else 0,
            "end_line": int(link.get("end_line") or 0) if located else 0,
            "state": link["state"],
            "changed_since": link.get("changed_since") or "",
            "suggestion": (link.get("suggestion") or "") if suggestion else "",
            "was_path": was_path,
            "was_symbol": was_symbol,
        }
    )


def relocated(links: Sequence[Mapping[str, Any]]) -> list[CodeLink]:
    """Of the links a read serves for one memory (made from it as it is now, `current`,
    in repositories the caller may read), those now at another path or symbol than it was
    written against, by path and symbol: what a reader names beside the memory, whose
    text still says the old name. The `revise` policy's suggestion stays on memory.get."""
    moved = [a for a in links if code_change.relocation(a)]
    return [served_link(a, suggestion=False) for a in sorted(moved, key=_by_place)]


_IDENT = ("namespace", "agent", "user_id", "session_id", "memory_key")
Ident = tuple[str, str, str, str, str]


def _ident_of(row: Mapping[str, Any]) -> Ident:
    return cast(Ident, tuple(str(row[c]) for c in _IDENT))


def _identity(input: Any, hit: Any) -> Ident | None:
    """(namespace, agent, user_id, session_id, memory_key) of the memory the hit was read
    from; None when its leg did not read who wrote it."""
    who = getattr(hit, "_row_identity", None)
    if who is None:
        return None
    return (str(getattr(hit, "namespace", "") or input.namespace), *who, str(hit.memory_key))


async def _hit_links(
    input: Any, hits: list[Any]
) -> tuple[list[Ident | None], dict[Ident, list[LinkRow]]]:
    """Each hit's memory identity, and the live links of those memories."""
    if not code.code_namespaces() or not hits:
        return [None] * len(hits), {}
    idents = [_identity(input, h) for h in hits]
    links: dict[Ident, list[LinkRow]] = defaultdict(list)
    for a in await store.live_links(input.org, sorted({i for i in idents if i})):
        links[_ident_of(a)].append(a)
    return idents, links


def _heads_of(
    org: str,
    idents: list[Ident | None],
    links: dict[Ident, list[LinkRow]],
    heads: list[dict[str, Any]],
) -> list[dict[str, Any] | None]:
    """Each hit's served memory head with its current links as `links`; None for a hit
    whose memory holds no link."""
    out: dict[Ident, dict[str, Any]] = {}
    for h in heads:
        ident = _ident_of(h)
        mine = [a for a in links.get(ident, []) if a["memory_id"] == str(h["mid"])]
        if mine:
            out[ident] = {**h, "links": current(org, h, mine)}
    return [out.get(i) if i else None for i in idents]


async def hit_memories(input: Any, hits: list[Any]) -> list[dict[str, Any] | None]:
    """Each search hit's stored memory head, with its live links as `links`: the memory
    the hit was read from; None when that is not known, or when it holds no links (no
    memory head is read for those). The heads are read inside the request's read scope,
    and a scope that does not resolve raises before a link is read."""
    scope = request_scope()
    # whether a repository is indexed, then each hit's memory is asked for its trunk
    with derived_once():
        idents, links = await _hit_links(input, hits)
        heads = await store.served_heads(input.org, sorted(links), scope=scope) if links else []
        return _heads_of(input.org, idents, links, heads)


async def _annotation_reads(
    input: Any, hits: list[Any], scope: ReadFilters
) -> tuple[list[dict[str, Any] | None], set[str], dict[str, str]]:
    """`hit_memories` with its heads read inside `scope`, the code namespaces the caller
    may read and the code-change policies: the last two read beside the memory heads, and
    only once a hit holds a link."""
    idents, links = await _hit_links(input, hits)
    if not links:
        return [None] * len(hits), set(), {}
    heads, seen, policies = await asyncio.gather(
        store.served_heads(input.org, sorted(links), scope=scope),
        readable_namespaces(input.org, {a["code_namespace"] for v in links.values() for a in v}),
        store.code_change_policies(input.org, sorted({i[0] for i in links})),
    )
    return _heads_of(input.org, idents, links, heads), seen, policies


def unlinked(hit: Any) -> bool:
    """The hit was read from a memory's own row, shows no link state and its text names a
    file (`files.names_file`): the read has no comparison with code to show for
    it. A link it holds is pending or in a repository the caller may not read."""
    if getattr(hit, "code_state", "") or getattr(hit, "_row_identity", None) is None:
        return False
    row = getattr(hit, "row", None)  # a listed row (the startup recall), not a search hit
    text = getattr(hit, "content_excerpt", None) if row is None else row.value
    return names_file(str(text or ""))


async def annotate_hits(input: Any, hits: list[Any]) -> None:
    """Set each search hit's `code_state` to its worst link in a repository the caller
    may read (`unlinked` for one that names a file and shows none, `unlinked`),
    `code_changed_since` to the commit of that state (`code_change.worst_commit`),
    `code_rev` to the commit that link was anchored at (`code_change.anchored_commit`)
    and `code_moved` to those of the links now at another path or symbol than the
    memory was written against (`relocated`; the links themselves on `_code_links`),
    mark for a lower rank (`_code_ranked_down`) the hits whose code changed or went,
    and drop, in place, the hits about code that is gone (`code_change.hidden`). When
    the links cannot be read a hit gets the `unlinked` label alone, which needs no link.
    The heads are read inside the request's read scope."""
    # asked before the `try`: a scope that does not resolve refuses the request before any
    # read, and is not noted as unread links
    scope = request_scope()
    try:
        # each hit's memory is asked for its trunk, and the gate for each link's repository
        with derived_once():
            memories, seen, policies = await _annotation_reads(input, hits, scope)
    except Exception as e:  # noqa: BLE001 — the links are additive to the read
        degradations.partial("memory.search", "code_links_unread", e)
        log.debug("code links unavailable: %s", e)
        for h in hits:
            if unlinked(h):
                h.code_state = code_change.UNLINKED
        return
    kept = []
    for h, m in zip(hits, memories, strict=True):
        links: list[LinkRow] = (m or {}).get("links", [])
        # a link into code the caller may not read counts as live: whether a hit goes
        # must not tell them that code is gone
        judged = [a if a["code_namespace"] in seen else a | {"state": "fresh"} for a in links]
        # a pending link keeps the memory: its code may yet exist
        if m and _hidden(m, judged, policies):
            continue
        shown = [
            a for a in links if a["state"] in code_change.STATE_RANK and a["code_namespace"] in seen
        ]
        h._code_links = shown
        h.code_state = code_change.worst([a["state"] for a in shown])
        h.code_changed_since = code_change.worst_commit(shown)
        h.code_rev = code_change.anchored_commit(shown)
        h.code_moved = relocated(shown)
        # the served window moves it down after the verdict (`code_change.rank_down`)
        h._code_ranked_down = bool(
            m
            and settings.memory_code_links_enabled
            and h.code_state in code_change.DEMOTED
            and not code_change.held(m)
        )
        if unlinked(h):
            h.code_state = code_change.UNLINKED
        kept.append(h)
    hits[:] = kept


def _hidden(memory: dict[str, Any], links: list[LinkRow], policies: dict[str, str]) -> bool:
    if not settings.memory_code_links_enabled:
        return False  # links that are not kept current never hide a memory
    policy = code_change.policy_of(policies.get(str(memory["namespace"]), ""))
    complete = all(a["complete"] for a in links)
    states = [a["state"] for a in links]
    return code_change.hidden(states, complete, policy, code_change.held(memory))
