"""The documents that rest on a decision (a live `rests_on` edge to its key), as the caller
may know of them: what decision.record and decision.outcome name when they change a
decision, and what memory.backlinks lists for a decision key. Also the pages a decision
purge settles (`focus_resting`), and the decision mark rows an erasure left naming an
erased namespace's decision (`erased_residue`)."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from server.core.repo_base import _CHClient
from server.knowledge.app import link_targets, links_read
from server.knowledge.domain import marks
from server.knowledge.domain.decision_links import join_address, split_address
from server.knowledge.domain.decision_marks import addresses_in, namespace_needles
from server.knowledge.store import document_links, document_marks
from server.memory.api.models_decision import RestingDocumentOut
from server.memory.app import decision_targets

RESTING_LISTED: Final = 20  # not a setting: the documents an answer lists
# Not a setting: the resting documents an answer reads, readable or not.
RESTING_COUNTED: Final = 1000


@dataclass(frozen=True)
class RestingDocuments:
    listed: list[RestingDocumentOut]
    total: int

    def sentence(self, keys: Sequence[str]) -> str:
        """`3 documents rest on decision:<hex>, which this call changed: <titles>. Tell the
        user; update the ones you wrote with knowledge.upsert.`; one document `1 document
        rests on`, several keys `decision:a and decision:b`, the titles joined by `; ` with
        `and n more` past those listed."""
        rest = "1 document rests" if self.total == 1 else f"{self.total} documents rest"
        titles = "; ".join(d.title for d in self.listed)
        more = self.total - len(self.listed)
        if more > 0:
            titles += f" and {more} more"
        return (
            f"{rest} on {_joined(keys)}, which this call changed: {titles}. "
            "Tell the user; update the ones you wrote with knowledge.upsert."
        )


NONE_RESTING: Final = RestingDocuments([], 0)


def _joined(keys: Sequence[str]) -> str:
    """`a`, `a and b`, `a, b and c`: `sentence` is only called with the keys that changed."""
    *head, last = keys
    return f"{', '.join(head)} and {last}" if head else last


async def resting_documents(
    org: str, namespace: str, keys: Sequence[str], *, cap: int = RESTING_LISTED
) -> RestingDocuments:
    """Of the first RESTING_COUNTED documents in (namespace, source_uri) order that rest on
    any of the decisions `keys` of `namespace`, the live ones the caller may know of
    (`link_targets.readable`): at most `cap` listed, and their count. A document is its
    namespace's under any read scope, as `knowledge.*` reads it."""
    pages = await document_links.resting_pages(org, namespace, keys, limit=RESTING_COUNTED)
    if not pages:
        return NONE_RESTING
    known = await link_targets.readable(org, pages)
    # Liveness and the count from the heads, which follow the Postgres document authority
    # and read no title or text; titles only for the documents listed.
    heads = await link_targets.document_heads(org, [p for p in pages if p in known])
    live = [p for p in pages if p in heads]
    titles = await links_read.titles(org, live[:cap])
    listed = [
        # One the titles read misses (deleted since, or a commit ClickHouse lacks yet) is
        # named by its source_uri, so the list and the count agree.
        RestingDocumentOut(namespace=ns, source_uri=uri, title=titles.get((ns, uri)) or uri)
        for ns, uri in live[:cap]
    ]
    return RestingDocuments(listed, len(live))


# not a setting: pages one purge group focuses; past it, the sweep
FOCUS_RESTING_MAX: Final = 10_000


async def focus_resting(org: str, namespace: str, keys: Sequence[str]) -> int:
    """Queue the documents resting on `keys` in `namespace`, whose decisions a purge
    removed with every version (so no delta read sees them), and those whose decision
    mark rows name one of them, as `settle` focus items. The pages queued."""
    from server.knowledge.app import anchor_reconcile  # the purge's import graph stays small

    if not keys:
        return 0
    linked = await document_links.resting_pages(org, namespace, keys, limit=FOCUS_RESTING_MAX)
    needles = [json.dumps(join_address(namespace, k)) for k in keys]
    marked = await document_marks.pages_naming(org, needles, limit=FOCUS_RESTING_MAX)
    pages = sorted(set(linked) | set(marked))[:FOCUS_RESTING_MAX]
    await anchor_reconcile.focus(org, documents=pages, live_only=True, settle=True)
    return len(pages)


@dataclass(frozen=True)
class ErasedResidue:
    rows: int  # mark rows naming an address in `addresses`
    pages: tuple[tuple[str, str], ...]  # their documents, sorted
    addresses: frozenset[str]  # erased-namespace addresses holding no row


NO_RESIDUE: Final = ErasedResidue(0, (), frozenset())


async def erased_residue(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> ErasedResidue:
    """The `decision` mark rows outside `namespaces` whose newest version names an
    address in them whose decision holds no row (rolling-upgrade rule: what an erasure
    step below this build left), with their pages and those addresses."""
    rows = await document_marks.decision_rows_naming(
        org, namespace_needles(namespaces), outside=namespaces, ch=ch
    )
    if not rows:
        return NO_RESIDUE
    named = [addresses_in(marks.decode_parts(r.parts), namespaces) for r in rows]
    by_ns: dict[str, set[str]] = defaultdict(set)
    for address in set().union(*named):
        ns, key = split_address(address)
        by_ns[ns].add(key)
    gone: set[str] = set()
    for ns, keys in sorted(by_ns.items()):
        states = await decision_targets.key_states(org, ns, sorted(keys))
        gone |= {join_address(ns, k) for k, s in states.items() if not s.exists}
    hit = [(r, n & gone) for r, n in zip(rows, named, strict=True) if n & gone]
    return ErasedResidue(
        len(hit),
        tuple(sorted({(r.namespace, r.source_uri) for r, _ in hit})),
        frozenset().union(*(n for _, n in hit)),
    )
