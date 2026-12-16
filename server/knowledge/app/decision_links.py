"""What a document's `decisions:` entries do on a write: each resolved for its writer,
the rests_on edges and `fm_links` pairs they plan, the warnings stored with the parse
record and the decision parts the write closes; and the warnings a write answers,
worded for its writer.

A request links what its caller reads (VIEWER on the namespace and a live decision row
in its read scope). A write no request makes (the repository mirror, a source sync, the
reconcile) links its own namespace's decisions, and another namespace's only when a
request verified the writer's grant while the gate was closed (`verified`); a document
whose text is changed outside Loom links only its own namespace. Pairs and new edges
wait for the fleet gate (`decision_gate`): while it is closed every key is stored
`not_linked_yet`, and the edges and parts the text no longer names still end.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Final, cast

from server.core.background import gather_or_cancel
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.api.models_anchors import DecisionWarningCode, DecisionWarningOut
from server.knowledge.app import decision_mark_reads
from server.knowledge.domain import document_links as rules
from server.knowledge.domain import marks
from server.knowledge.domain.decision_links import FM_KEY, DecisionRef, join_address, parse_ref
from server.knowledge.domain.document_links import (
    READ_SLACK_S,
    UNVERIFIED,
    VERIFIED,
    EdgeFacts,
    Linkable,
    LinkDiff,
    LinkWarning,
)
from server.knowledge.domain.frontmatter import Refused
from server.knowledge.domain.mark_notes import decision_warning_text, merge_warning_text
from server.knowledge.domain.marks import Mark
from server.knowledge.domain.text_owner import owned_outside_loom
from server.knowledge.store.documents import DocumentRow
from server.memory.app import decision_targets
from server.memory.app.decision_targets import Resolution
from server.observability.invocation import call_transport

# the changes an open decision part names that a revision still naming its key keeps
_DEPARTED: Final = frozenset({"superseded", "retired", "expired"})


@dataclass(frozen=True)
class DecisionPlan:
    """One document's `decisions:` as one parse resolves them."""

    diff: LinkDiff = field(default_factory=LinkDiff)  # rests_on edge writes
    warnings: tuple[LinkWarning, ...] = ()  # stored in link_warnings, in entry order
    # entry as written -> the namespaces the writer reads that hold an unknown bare key
    hints: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    dropped: tuple[str, ...] = ()  # open part keys the text no longer names
    gone: tuple[str, ...] = ()  # open part keys named with no live edge after the plan


def _bare(entry: str) -> bool:
    ref = parse_ref(entry, "")
    return ref is not None and not ref.namespace


async def _resolved(
    org: str,
    doc_ns: str,
    refs: Sequence[tuple[str, DecisionRef]],
    *,
    request: bool,
    outside: bool,
    verified: Collection[str],
) -> dict[str, Resolution | None]:
    """Address -> how each of `refs` links for the writer (None: a worker cannot check a
    grant on its namespace, which no request verified)."""
    out: dict[str, Resolution | None] = {}
    wanted: list[tuple[str, DecisionRef]] = []
    for entry, ref in refs:
        if ref.namespace == doc_ns or (not outside and (request or ref.address in verified)):
            wanted.append((entry, ref))
        elif outside:
            out[ref.address] = Resolution("own_namespace_only")
        else:
            out[ref.address] = None
    if not wanted:
        return out
    if request:
        found = await decision_targets.resolve_refs(
            org,
            [(r.namespace, r.key) for _, r in wanted],
            home_ns=doc_ns,
            may_read_ns=decision_mark_reads.reads_namespace(org),
            bare=[(r.namespace, r.key) for e, r in wanted if _bare(e)],
        )
        return out | {f"{ns}/{key}": res for (ns, key), res in found.items()}
    # no request: each namespace judged whole, as its own (a verified grant, or the
    # document's own namespace)
    by_ns: defaultdict[str, list[str]] = defaultdict(list)
    for _, r in wanted:
        by_ns[r.namespace].append(r.key)
    for found in await gather_or_cancel(
        *(
            decision_targets.resolve_refs(
                org, [(ns, k) for k in keys], home_ns=ns, may_read_ns=None
            )
            for ns, keys in by_ns.items()
        )
    ):
        out |= {f"{ns}/{key}": res for (ns, key), res in found.items()}
    return out


async def resolve_for_write(
    org: str,
    doc: DocumentRow,
    entries: Sequence[str],
    *,
    current: Sequence[EdgeFacts],
    open_mark: Mark | None,
    verified: Collection[str],
    gate_open: bool,
) -> DecisionPlan:
    """Resolve a parse's `decisions:` `entries` for the writer of `doc`: `current` its
    live rests_on edges, `open_mark` its open decision mark, `verified` the addresses a
    request verified while the gate was closed. A live edge whose address is still named
    stays as it is; the other addresses are resolved, and linked when the gate is open.
    A failed resolution read propagates: the effects fail as any effects read does."""
    ns = doc.namespace
    declared = rules.declared_refs(entries, ns)
    named = {r.address for _, r in declared.refs}
    live = {join_address(e.target_namespace, e.target_uri) for e in current if e.target_key}
    indexed: list[tuple[int, LinkWarning]] = list(declared.warnings)
    linkable: list[Linkable] = []
    hints: dict[str, tuple[str, ...]] = {}
    request = bool(call_transport())
    outside = owned_outside_loom(doc.source_uri, doc.tags, doc.actor)
    parts = (
        {p["key"]: p for p in marks.open_parts(open_mark)}
        if open_mark is not None and open_mark.open
        else {}
    )
    if not gate_open:
        found = (
            await _resolved(org, ns, declared.refs, request=True, outside=outside, verified=())
            if request and declared.refs
            else {}
        )
        for entry, ref in declared.refs:
            res = found.get(ref.address)
            ok = res is not None and res.code == "linkable" if request else ref.address in verified
            detail = VERIFIED if ok else ""
            indexed.append(
                (declared.order[ref.address], LinkWarning("not_linked_yet", FM_KEY, entry, detail))
            )
    else:
        new = [(e, r) for e, r in declared.refs if r.address not in live]
        found = (
            await _resolved(org, ns, new, request=request, outside=outside, verified=verified)
            if new
            else {}
        )
        checked_at = naive_utc_now_ms() - timedelta(seconds=READ_SLACK_S)
        for entry, ref in new:
            i, res = declared.order[ref.address], found[ref.address]
            if res is None:
                indexed.append((i, LinkWarning("unknown", FM_KEY, entry, UNVERIFIED)))
            elif res.code == "linkable" and res.state is not None:
                linkable.append(Linkable(ref.address, res.state, checked_at))
            elif res.code == "not_live" and res.state is not None and res.state.departure:
                indexed.append((i, LinkWarning("not_live", FM_KEY, entry, res.state.departure)))
            elif res.code == "own_namespace_only":
                indexed.append((i, LinkWarning("own_namespace_only", FM_KEY, entry)))
            else:
                indexed.append((i, LinkWarning("unknown", FM_KEY, entry)))
                if res.elsewhere:
                    hints[entry] = res.elsewhere
        for entry, ref in declared.refs:
            p = parts.get(ref.address)
            if ref.address in live and p is not None and p["change_kind"] in _DEPARTED:
                warning = LinkWarning("still_names_changed", FM_KEY, entry, p["change_kind"])
                indexed.append((declared.order[ref.address], warning))
    diff = rules.plan_rests_on(
        current, declared=named, linkable=linkable, org=org, new_id=lambda: str(uuid.uuid4())
    )
    linked = (live & named) | {item.address for item in linkable}
    dropped: list[str] = []
    gone: list[str] = []
    for key in parts:
        part = parse_ref(key, "")
        if part is None or not part.namespace:  # an erased decision's key, which no entry names
            gone.append(key)
        elif part.address not in named:
            dropped.append(key)
        elif part.address not in linked:
            gone.append(key)
    indexed.sort(key=lambda iw: iw[0])
    return DecisionPlan(diff, tuple(w for _, w in indexed), hints, tuple(dropped), tuple(gone))


def merge_warnings_out(refused: Sequence[Refused]) -> list[DecisionWarningOut]:
    """The items of a `decisions` argument that were not merged, each with its sentence."""
    return [
        DecisionWarningOut(
            key=r.item, code=r.code, message=merge_warning_text(r.item, r.code, r.detail)
        )
        for r in refused
    ]


async def decision_warnings_out(
    org: str,
    doc_namespace: str,
    *,
    loom_held: bool,
    warnings: Sequence[LinkWarning],
    hints: Mapping[str, tuple[str, ...]],
    open_mark: Mark | None,
) -> list[DecisionWarningOut]:
    """The `decisions` warnings a write answers, worded for its writer
    (`mark_notes.decision_warning_text`): one decision read for the keys the sentences
    name (the changed decisions still named, and the successors of those that left),
    read as unread when it fails."""
    named = [w for w in warnings if w.key == FM_KEY]
    if not named:
        return []
    refs = {w.declared: parse_ref(w.declared, doc_namespace) for w in named}
    still = any(w.code == "still_names_changed" for w in named)
    departed = [
        (r.namespace, r.key)
        for w in named
        if w.code == "not_live" and (r := refs[w.declared]) is not None
    ]
    page_marks = [open_mark] if still and open_mark is not None else []
    page = (
        await decision_mark_reads.page_decisions(org, page_marks, departed=departed)
        if page_marks or departed
        else decision_mark_reads.NO_DECISIONS
    )
    parts = {p["key"]: p for p in marks.open_parts(open_mark)} if open_mark is not None else {}
    out: list[DecisionWarningOut] = []
    for w in named:
        ref = refs[w.declared]
        view = successor = None
        if ref is not None and w.code == "still_names_changed" and ref.address in parts:
            view = page.served(parts[ref.address], doc_namespace)
        if ref is not None and w.code == "not_live":
            state = page.states.get((ref.namespace, ref.key))
            if state is not None and state.successor_key:
                successor = page.decision((ref.namespace, state.successor_key), doc_namespace)
        message = decision_warning_text(
            w,
            doc_namespace=doc_namespace,
            loom_held=loom_held,
            view=view,
            successor=successor,
            elsewhere=hints.get(w.declared, ()),
        )
        out.append(
            DecisionWarningOut(
                key=w.declared, code=cast(DecisionWarningCode, w.code), message=message
            )
        )
    return out
