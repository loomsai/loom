"""Whether the source each listed proposal states can still be read by the caller.

A proposal's `source_trace` is what its writer stated: a conversation, a reviewed
learning, a run, two sessions compared, an imported document, a memory of another
namespace. Loom stores it and does not verify that the text came from it. For the rows
of one page this module reads, once a kind, which of the stated references exist where
the caller may read them, each kind through the function its own read op uses and inside
the request's `(org, namespace)`, except a memory's, read in the namespace it names.

A source that does not exist and one the caller may not read are one state,
`unavailable`, which serves no reference. A kind whose read op refuses the caller is
not read at all, and a kind whose read failed leaves its rows with no state.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence

import server.memory.store as memory_repo
from server.core import ch_params
from server.identity.app.restricted_access import reads_named_namespace
from server.identity.domain.read_scope import ReadFilters
from server.knowledge.app import conversations, document_reads
from server.knowledge.app.citations import MAX_NAMESPACES
from server.knowledge.domain.assigned_source import is_copy_address
from server.memory.api.models_proposals import ProposalSource
from server.memory.app.learning_access import candidate_visible
from server.memory.domain.provenance import SourceState, classify_trace, settled_state
from server.memory.store import learnings as learnings_repo
from server.observability import degradations
from server.tasks.app import run as runs
from server.tasks.domain.session_runs import is_curator_run_id

log = logging.getLogger(__name__)


async def _learnings(org: str, namespace: str, refs: list[str], scope: ReadFilters) -> set[str]:
    """The candidates of the namespace the caller sees: a private one needs an
    administrator. None for a narrowed token, which `learnings.list` refuses."""
    if scope.narrowed:
        return set()
    kinds: dict[str, str] = {}
    for part in ch_params.chunks(refs):
        kinds |= await learnings_repo.candidate_kinds(org, namespace, part)
    visible = {kind: await candidate_visible(org, namespace, kind) for kind in set(kinds.values())}
    return {candidate for candidate, kind in kinds.items() if visible[kind]}


async def _runs(org: str, namespace: str, refs: list[str], scope: ReadFilters) -> set[str]:
    """The runs the namespace's ledger holds. A row of the curator's own, a pass's or a
    request's, is no proposal's source. None for a narrowed token, which `run.get`
    refuses."""
    if scope.narrowed:
        return set()
    found: set[str] = set()
    for part in ch_params.chunks([(namespace, r) for r in refs if not is_curator_run_id(r)]):
        found |= {run_id for _, run_id in await runs.existing_run_ids(org, set(part))}
    return found


async def _contrasts(org: str, namespace: str, refs: list[str], scope: ReadFilters) -> set[str]:
    """The sessions that hold a run of the namespace. None for a narrowed token, which
    `run.list` refuses."""
    if scope.narrowed:
        return set()
    found: set[str] = set()
    for part in ch_params.chunks(refs):
        found |= await runs.sessions_with_runs(org, namespace, part)
    return found


async def _documents(org: str, namespace: str, refs: list[str], scope: ReadFilters) -> set[str]:
    """The addresses that hold a live document of the namespace, which every read scope
    reads. An assigned source's copy is admitted for one reader by its access list,
    which a listing does not check: its address is not looked up."""
    found: set[str] = set()
    for part in ch_params.chunks([r for r in refs if not is_copy_address(r)]):
        found |= set(await document_reads.document_heads(org, namespace, part))
    return found


async def _memories(org: str, namespace: str, refs: list[str], scope: ReadFilters) -> set[str]:
    """The `<namespace>/<key>` references whose key is undeleted in a namespace the caller
    reads, under any agent, user and session its read scope reaches. Not the request's
    namespace: the one each reference names, checked once and read in one bulk read,
    every named namespace side by side. A page reads at most the citation check's
    `MAX_NAMESPACES` namespaces, the first it names; a reference into any other is not
    found."""
    keys: dict[str, list[str]] = {}
    for ref in refs:
        named, _, key = ref.partition("/")
        if named in keys or len(keys) < MAX_NAMESPACES:
            keys.setdefault(named, []).append(key)

    async def held(named: str, wanted: list[str]) -> set[str]:
        if not await reads_named_namespace(
            org, named, op="memory.proposals", transport="proposal_source"
        ):
            return set()
        at = memory_repo.Identity(org=org, namespace=named, agent="*", user_id="*", session_id="*")
        found: set[str] = set()
        for part in ch_params.chunks(wanted):
            rows = await memory_repo.get_many_by_keys(at, part, scope=scope)
            found |= {f"{named}/{r.memory_key}" for r in rows}
        return found

    return set().union(*await asyncio.gather(*(held(n, k) for n, k in keys.items())))


_Read = Callable[[str, str, list[str], ReadFilters], Awaitable[set[str]]]
# One read a kind of `LOOKUP_KINDS`.
_READS: dict[str, _Read] = {
    "conversation": conversations.readable_threads,
    "learning": _learnings,
    "run": _runs,
    "contrast": _contrasts,
    "document": _documents,
    "memory": _memories,
}


async def _readable(
    kind: str, org: str, namespace: str, refs: list[str], scope: ReadFilters
) -> set[str] | None:
    """The references of `kind` among `refs` the caller can read; None when the read
    failed: the listing never fails on a source read, and an unread source has no state."""
    try:
        return await _READS[kind](org, namespace, refs, scope)
    except Exception as e:  # noqa: BLE001 — the listing never fails on a source read
        degradations.partial("memory.proposals", "sources_unread", e)
        log.warning("memory.proposals: %s sources unreadable for %s: %s", kind, namespace, e)
        return None


async def sources(
    org: str, namespace: str, rows: Sequence[tuple[str, str]], scope: ReadFilters
) -> list[ProposalSource]:
    """The `ProposalSource` of each `(source_class, source_trace)` in `rows`, in order.
    The references are collected by kind without duplicates and each kind is read once,
    side by side; a kind no row names is not read, so a page with no trace reads
    nothing."""
    stated = [classify_trace(trace) for _, trace in rows]
    wanted: dict[str, dict[str, None]] = {}
    for source in stated:
        if settled_state(source) is None:
            wanted.setdefault(source.kind, {}).update(dict.fromkeys(source.refs))
    read = await asyncio.gather(
        *(_readable(kind, org, namespace, list(refs), scope) for kind, refs in wanted.items())
    )
    readable = dict(zip(wanted, read, strict=True))
    out: list[ProposalSource] = []
    for (source_class, _), source in zip(rows, stated, strict=True):
        state: SourceState | None = settled_state(source)
        if state is None:
            can = readable[source.kind]
            if can is None:
                state = ""
            else:
                state = "readable" if can.issuperset(source.refs) else "unavailable"
        out.append(
            ProposalSource(
                source_class=source_class,
                kind=source.kind,
                refs=list(source.refs) if state == "readable" else [],
                state=state,
            )
        )
    return out
