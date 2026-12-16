"""The decisions a page of documents rests on, as one reader may know of them: the text
of each decision part of their marks and each entry of a document's Rests on list, read
in the reader's scope at serve time. Marks and edges hold keys, kinds and versions only;
scenarios, outcomes and who changed a decision come from here (`decision_targets`).

`page_decisions` reads what the reader may know of every decision a page's decision
marks name, with a get's Rests on keys and the state of those of them that left;
`DecisionPage.served` words one part and runs no statement. A get's Rests on list is the
`decisions` entries of its parse record (`rests_on_entries`, read with its sections) and
its rests_on edges (read with its other links), and `rests_on_out` serves it. A failed
decision read serves its parts and entries as unread: never as current, and never as
decisions the reader may not read, which would send them to a steward.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Final, Literal, NamedTuple, cast, get_args

from server.auth.authz import row_in_scope
from server.core.background import gather_or_cancel
from server.core.error_summary import error_summary
from server.knowledge.api.models_anchors import DecisionPartOut, RestsOnOut
from server.knowledge.domain import marks
from server.knowledge.domain.decision_links import (
    DECISIONS_MAX,
    FM_KEY,
    ChangeKind,
    display_key,
    join_address,
    parse_ref,
    split_address,
)
from server.knowledge.domain.document_links import UNVERIFIED, LinkWarning, decode_link_warnings
from server.knowledge.domain.mark_notes import (
    UNREAD_DECISION,
    UNREADABLE_DECISION,
    ServedDecision,
    actor_label,
    change_form,
    day,
    decision_hint,
    rests_on_message,
    successor_scenario,
)
from server.knowledge.domain.marks import Mark, Part, parsed_at
from server.knowledge.store.document_links import LinkRow
from server.knowledge.store.document_parses import SectionIndexRow
from server.memory.app import decision_targets
from server.memory.app.decision_targets import Departure, KeyState, ReaderView, Ref
from server.memory.domain.decision_schema import is_decision_key
from server.memory.domain.pr_block import cut_at_word
from server.observability import degradations
from server.operations.base import Role

OUTCOME_CHARS: Final = 100  # not a setting: an outcome quoted in a note
HINTED_KEYS_MAX: Final = 5  # not a setting: unknown bare keys a get looks a namespace hint up for
Hints = Mapping[str, tuple[str, ...]]  # a bare decision key -> the namespaces to name it in
# the warnings that name an entry of the `decisions` list, and those that name none
_NAMING = frozenset({"not_linked_yet", "unknown", "not_live", "own_namespace_only"})
_LOOSE = frozenset({"not_a_key", "limit_exceeded"})


def _kind(text: str) -> ChangeKind | Literal[""]:
    """A part's stored change kind; '' for one this build does not know."""
    return cast(ChangeKind, text) if text in get_args(ChangeKind) else ""


def _cut(text: str) -> str:
    return cut_at_word(text, OUTCOME_CHARS)


@dataclass(frozen=True)
class DecisionPage:
    """What the reader may know of each decision a page names, by (namespace, key), and the
    state of each decision a Rests on list names as gone (how it left, its successor)."""

    views: Mapping[Ref, ReaderView] = field(default_factory=dict)
    states: Mapping[Ref, KeyState] = field(default_factory=dict)
    read: bool = True  # False: the read failed; every decision reads unread, not unreadable

    def decision(self, ref: Ref, doc_namespace: str) -> ServedDecision:
        """The decision at `ref` as the reader may know of it, for a document in
        `doc_namespace`, naming no change."""
        if not self.read:
            return UNREAD_DECISION
        view = self.views.get(ref)
        if view is None or not view.readable:
            return UNREADABLE_DECISION
        return ServedDecision(
            readable=True,
            namespace=ref[0],
            key=ref[1],
            printed=display_key(join_address(*ref), doc_namespace),
            stage=view.stage,
            scenario=view.scenario,
            outcome=_cut(view.outcome),
            realized_outcome=_cut(view.realized_outcome),
            worked=view.success,
        )

    def served(self, part: Part, doc_namespace: str) -> ServedDecision:
        """A decision part as the reader may know of it: its change only with its
        decision, its successor only when readable too, and who made the change. A key
        that is no address (an erased decision's) reads unreadable."""
        ref = split_address(part["key"])
        d = self.decision(ref, doc_namespace)
        if not d.readable:
            return d
        kind = _kind(part["change_kind"])
        s_ref = split_address(part["successor"])
        succ = self.decision(s_ref, doc_namespace) if is_decision_key(s_ref[1]) else None
        shown = succ if succ is not None and succ.readable else None
        if kind == "superseded" and shown is not None:
            writer = self.views[s_ref].writer
        elif kind in ("revised", "outcome_recorded"):
            writer = self.views[ref].writer
        else:
            writer = ""
        return replace(
            d,
            change_kind=kind,
            changed_at=parsed_at(part["changed_at"]) if part["changed_at"] else None,
            worked=part["worked"],
            successor=part["successor"] if shown is not None else "",
            successor_printed=shown.printed if shown is not None else "",
            successor_readable=shown is not None,
            successor_scenario=successor_scenario(succ),
            successor_outcome=shown.outcome if shown is not None else "",
            changed_by=actor_label(writer),
            revision_used=int(part["revision_used"]),
            revision_now=int(part["revision_now"]),
        )


NO_DECISIONS = DecisionPage()


def _refs(page_marks: Iterable[Mark], extra: Iterable[Ref]) -> list[Ref]:
    """Every decision the decision parts of `page_marks` name (each part's and its
    successor's), then `extra`, once each; a key that is no address is left out."""
    named = [
        split_address(a)
        for m in page_marks
        if m.cause == "decision"
        for p in m.parts
        for a in (p["key"], p["successor"])
    ]
    return [r for r in dict.fromkeys([*named, *extra]) if r[0] and is_decision_key(r[1])]


async def _key_states(org: str, refs: Sequence[Ref]) -> dict[Ref, KeyState]:
    by_ns: dict[str, list[str]] = {}
    for ns, key in refs:
        by_ns.setdefault(ns, []).append(key)
    found = await gather_or_cancel(
        *(decision_targets.key_states(org, ns, keys) for ns, keys in by_ns.items())
    )
    return {(ns, k): s for ns, states in zip(by_ns, found, strict=True) for k, s in states.items()}


async def page_decisions(
    org: str, page_marks: Iterable[Mark], extra: Iterable[Ref] = (), *, departed: Iterable[Ref] = ()
) -> DecisionPage:
    """What the reader may know of the decisions `page_marks`' decision parts name and of
    `extra` (a get's Rests on keys), one `decision_targets.reader_view`; beside it, the
    state of each of `departed` (Rests on keys that left: how, and their successors,
    whose views follow). A failed read is degraded (`decisions_unread`) and served as
    unread."""
    refs = _refs(page_marks, extra)
    gone = list(dict.fromkeys(departed))
    if not refs and not gone:
        return NO_DECISIONS
    try:
        views, states = cast(
            tuple[dict[Ref, ReaderView], dict[Ref, KeyState]],
            await gather_or_cancel(decision_targets.reader_view(org, refs), _key_states(org, gone)),
        )
        later = {(ns, s.successor_key) for (ns, _), s in states.items() if s.successor_key}
        if later := later - views.keys():
            views |= await decision_targets.reader_view(org, sorted(later))
    except Exception as e:  # noqa: BLE001 — a failed decision read serves its parts unread, never fails the marks read
        degradations.partial("knowledge", "decisions_unread", error_summary(e))
        return DecisionPage(read=False)
    return DecisionPage(views, states)


def decision_part_out(d: ServedDecision) -> DecisionPartOut:
    """A decision part's decision on the wire."""
    return DecisionPartOut(
        readable=d.readable,
        unread=d.unread,
        namespace=d.namespace,
        key=d.key,
        change_kind=d.change_kind,
        changed_at=d.changed_at,
        scenario=d.scenario,
        outcome=d.realized_outcome if d.change_kind == "outcome_recorded" else d.outcome,
        worked=d.worked,
        successor=d.successor,
        successor_readable=d.successor_readable,
        successor_scenario=d.successor_scenario,
        version_seen=d.revision_used,
        version_now=d.revision_now,
        changed_by=d.changed_by,
    )


# ---- A get's Rests on list ----


class RestsOnEntries(NamedTuple):
    """The `decisions` pairs and warnings of a document's parse record."""

    addresses: Sequence[str]  # in frontmatter order
    warnings: Sequence[LinkWarning]  # key decisions


def rests_on_entries(row: SectionIndexRow | None) -> RestsOnEntries | None:
    """The Rests on entries of a live parse record read with its links
    (`document_parses.section_index`); None without a record."""
    if row is None:
        return None
    return RestsOnEntries(
        [address for kind, address in row["fm_links"] if kind == FM_KEY],
        [w for w in decode_link_warnings(row["link_warnings"]) if w.key == FM_KEY],
    )


@dataclass(frozen=True)
class RestsOnRead:
    """What a get reads for its Rests on list: the document's live rests_on edges, and the
    `decisions` pairs and warnings of its parse record (`RestsOnEntries`)."""

    edges: Sequence[LinkRow]
    addresses: Sequence[str]  # in frontmatter order
    warnings: Sequence[LinkWarning]  # key decisions

    def entries(self, doc_namespace: str) -> dict[str, LinkWarning | None]:
        """Each address the list serves, with the first warning naming it: the declared
        addresses in frontmatter order, then those only a warning names, in frontmatter
        order (each entry of a parse written while links waited for the upgrade, which
        stores no pair)."""
        named: dict[str, LinkWarning] = {}
        for w in self.warnings:
            ref = parse_ref(w.declared, doc_namespace)
            if w.code in _NAMING and ref is not None:
                named.setdefault(join_address(*ref), w)
        return {a: named.get(a) for a in [*self.addresses, *named]}

    def departed(self, mark: Mark | None, doc_namespace: str) -> list[Ref]:
        """The decisions whose state the list words: those a `not_live` warning names,
        and those of edges a confirm kept after their decision left (no open part of
        `mark`)."""
        named = [
            parse_ref(w.declared, doc_namespace) for w in self.warnings if w.code == "not_live"
        ]
        open_keys = {p["key"] for p in marks.open_parts(mark)} if mark is not None else set()
        kept = [
            (e["target_namespace"], e["target_uri"])
            for e in self.edges
            if e["state"] == "deleted"
            and join_address(e["target_namespace"], e["target_uri"]) not in open_keys
        ]
        return [(r.namespace, r.key) for r in named if r is not None] + kept


def _bare(declared: str) -> str:
    """The key of an entry written without a namespace; '' for any other."""
    ref = parse_ref(declared, "")
    return ref.key if ref is not None and not ref.namespace else ""


def reads_namespace(org: str) -> Callable[[str], Awaitable[bool]]:
    """Whether the request's caller may read a namespace (VIEWER), a grant that cannot be
    verified counting as no: the namespace hint's check."""
    return lambda ns: row_in_scope(org, ns, Role.VIEWER, hides_answer=False)


async def namespace_hints(
    org: str, warnings: Iterable[LinkWarning], *, doc_namespace: str
) -> Hints | None:
    """The namespaces the reader may name each of the first HINTED_KEYS_MAX unknown bare
    keys `warnings` name in (`decision_targets.namespace_hints`); None, after a
    degradation note, when they could not be read."""
    keys = [
        key
        for w in warnings
        if w.code == "unknown" and w.detail != UNVERIFIED and (key := _bare(w.declared))
    ][:HINTED_KEYS_MAX]
    if not keys:
        return {}
    try:
        return await decision_targets.namespace_hints(
            org, keys, home_ns=doc_namespace, may_read_ns=reads_namespace(org)
        )
    except Exception as e:  # noqa: BLE001 — a hint read failure leaves the generic hint, never the get
        degradations.partial("knowledge", "decision_hints_unread", error_summary(e))
        return None


def rests_on_out(
    read: RestsOnRead,
    mark: Mark | None,
    page: DecisionPage,
    *,
    doc_namespace: str,
    hints: Hints | None,
) -> list[RestsOnOut]:
    """The Rests on list: one entry per address in frontmatter order
    (`RestsOnRead.entries`), each in the first state that holds (a link waiting for the
    upgrade; a live edge unread, unreadable, changed by an open part of `mark`, kept, or
    current; else not linked, as its warning says), then one per warning that names no
    address. `hints`: the namespaces each unknown bare key may be named in, None when they
    could not be read."""
    edges = {join_address(e["target_namespace"], e["target_uri"]): e for e in read.edges}
    parts = {p["key"]: p for p in marks.open_parts(mark)} if mark is not None else {}
    entry = _Entry(page, doc_namespace, hints)
    out = [
        entry.of(a, edges.get(a), parts.get(a), w) for a, w in read.entries(doc_namespace).items()
    ]
    return out + [_loose(w) for w in read.warnings if w.code in _LOOSE]


@dataclass(frozen=True)
class _Entry:
    """How `rests_on_out` serves one address."""

    page: DecisionPage
    doc_namespace: str
    hints: Hints | None

    def of(
        self, address: str, edge: LinkRow | None, part: Part | None, warning: LinkWarning | None
    ) -> RestsOnOut:
        ref = split_address(address)
        d = self.page.decision(ref, self.doc_namespace)
        if warning is not None and warning.code == "not_linked_yet":
            return self._out("not_linked_yet", address, d, warning)
        if edge is None:
            return self._not_linked(address, d, warning)
        if not d.readable:
            return _withheld(d)
        if part is not None:
            return self._changed(address, self.page.served(part, self.doc_namespace))
        left = self.page.states.get(ref)
        if edge["state"] == "deleted" and left is not None and left.departure is not None:
            return self._kept(address, d, edge, left, left.departure)
        return self._out("current", address, d, None)

    def _out(
        self,
        state: Literal["current", "changed", "kept", "not_linked", "not_linked_yet"],
        address: str,
        d: ServedDecision,
        warning: LinkWarning | None,
        *,
        message: str = "",
        reason: Literal["", "unknown", "not_live", "own_namespace_only"] = "",
        changed_kind: ChangeKind | Literal[""] = "",
        changed_at: datetime | None = None,
        successor: str = "",
        successor_scenario: str = "",
        kept_by: str = "",
        kept_at: datetime | None = None,
    ) -> RestsOnOut:
        ns, key = split_address(address)
        declared = (
            warning.declared if warning is not None else display_key(address, self.doc_namespace)
        )
        return RestsOnOut(
            state=state,
            readable=d.readable,
            namespace=ns,
            key=key,
            declared=declared,
            scenario=d.scenario,
            stage=d.stage,
            changed_kind=changed_kind,
            changed_at=changed_at,
            successor=successor,
            successor_scenario=successor_scenario,
            kept_by=kept_by,
            kept_at=kept_at,
            reason=reason,
            message=message or rests_on_message(state),
        )

    def _changed(self, address: str, d: ServedDecision) -> RestsOnOut:
        form = change_form(d)
        fields = {"s_scenario": d.successor_scenario, "date": day(d.changed_at)}
        message = rests_on_message(f"changed.{form}" if form else "changed", **fields)
        return self._out(
            "changed",
            address,
            d,
            None,
            message=message,
            changed_kind=d.change_kind,
            changed_at=d.changed_at,
            successor=d.successor,
            successor_scenario=d.successor_scenario,
        )

    def _successor(self, ns: str, state: KeyState | None) -> ServedDecision | None:
        """The decision that superseded a key of `ns` that left (`state`), as the reader may
        know of it; None when none did."""
        if state is None or state.departure != "superseded" or not state.successor_key:
            return None
        return self.page.decision((ns, state.successor_key), self.doc_namespace)

    def _kept(
        self, address: str, d: ServedDecision, edge: LinkRow, left: KeyState, how: Departure
    ) -> RestsOnOut:
        succ = self._successor(d.namespace, left)
        s_scenario = successor_scenario(succ)
        message = rests_on_message(
            f"kept.{how}",
            s_scenario=s_scenario,
            who=actor_label(edge["actor"]),
            date=day(edge["checked_at"]),
        )
        return self._out(
            "kept",
            address,
            d,
            None,
            message=message,
            changed_kind=how,
            successor=_address(succ),
            successor_scenario=s_scenario,
            kept_by=edge["actor"],
            kept_at=edge["checked_at"],
        )

    def _not_linked(
        self, address: str, d: ServedDecision, warning: LinkWarning | None
    ) -> RestsOnOut:
        """An address no live edge links: as its warning says (an erasure that ended the
        edge left none: as unknown). A decision that left before it was named is said to
        have left only to a reader of it, and is unread when the decisions could not be
        read."""
        ns, key = split_address(address)
        code = warning.code if warning is not None else "unknown"
        if code == "own_namespace_only":
            message = rests_on_message(code, doc_ns=self.doc_namespace)
            return self._out(
                "not_linked", address, d, warning, message=message, reason="own_namespace_only"
            )
        if code == "not_live" and d.unread:
            return _withheld(d)
        left = self.page.states.get((ns, key))
        departure = _departure(warning, left) if code == "not_live" and d.readable else None
        if departure is not None:
            succ = self._successor(ns, left)
            s_scenario = successor_scenario(succ)
            message = rests_on_message(f"not_live.{departure}", s_scenario=s_scenario)
            return self._out(
                "not_linked",
                address,
                d,
                warning,
                message=message,
                reason="not_live",
                changed_kind=departure,
                successor=_address(succ),
                successor_scenario=s_scenario,
            )
        if warning is not None and warning.code == "unknown" and warning.detail == UNVERIFIED:
            message = rests_on_message("unverified", ns=ns)
        else:
            declared = (
                warning.declared
                if warning is not None
                else display_key(address, self.doc_namespace)
            )
            message = rests_on_message("unknown", ns=ns)
            if bare := _bare(declared):
                message += decision_hint(bare, self.hints.get(bare) if self.hints else None)
        return self._out("not_linked", address, d, warning, message=message, reason="unknown")


def _withheld(d: ServedDecision) -> RestsOnOut:
    """An entry whose decision its reader may not read, or could not be read just now:
    named by its state alone."""
    state: Literal["unread", "unreadable"] = "unread" if d.unread else "unreadable"
    return RestsOnOut(state=state, readable=False, message=rests_on_message(state))


def _departure(warning: LinkWarning | None, state: KeyState | None) -> Departure | None:
    """How a decision left before it was named: as its state reads now, else as the
    warning stored it."""
    if state is not None and state.departure is not None:
        return state.departure
    detail = warning.detail if warning is not None else ""
    return cast(Departure, detail) if detail in get_args(Departure) else None


def _address(succ: ServedDecision | None) -> str:
    return join_address(succ.namespace, succ.key) if succ is not None and succ.readable else ""


def _loose(w: LinkWarning) -> RestsOnOut:
    """A warning that names no address: an entry that is no decision key, or the entries
    past the bound."""
    if w.code == "not_a_key":
        message = rests_on_message("not_a_key", declared=w.declared)
        return RestsOnOut(
            state="not_linked",
            readable=False,
            declared=w.declared,
            reason="not_a_key",
            message=message,
        )
    message = rests_on_message("limit_exceeded", n=w.detail, max=DECISIONS_MAX)
    return RestsOnOut(state="not_linked", readable=False, reason="limit_exceeded", message=message)
