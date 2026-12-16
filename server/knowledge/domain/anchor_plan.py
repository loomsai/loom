"""The merge of a document's stored anchor rows with what its new revision declares.

`to_resolve` says which declarations and sections need the code index; `plan` merges
what resolution found with the stored rows. A declaration in a section whose text did
not change keeps its row untouched, whoever writes: its follow state and its marks stay,
as does a row resolved in a scope repository the writer cannot read. A changed section
re-anchors its rows at the head and finds its automatic anchors again, a removed
declaration or section tombstones them, and each decision carries its cause for the
marks that follow. A draft's publish keeps the rows of the open parts its draft did not
address as they are (`PlanInput.held`). A section whose explicit declarations or
auto-anchors-off marker changed is found again too: neither is part of its text hash.
Where a found-again section's text and the scope stand, its followed rows keep their
place, follow state and marks (the follow leg's): a file anchor takes only the names it
tracks now, and an automatic anchor stays while the section names it. Automatic anchors
turned off tombstone their rows and stop their section's file anchors tracking, with the
cause `auto_off`. After a record that found no automatic anchors (parsed before them,
with them off, or by a writer who read no index) every section is found again, and what
that changes in the derived rows and the file anchors' tracking where the text and the
scope stand is `reparsed`, which closes nothing (D-07); a declaration removed or
resolved again keeps its cause.

Pure: no I/O.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal, TypedDict, cast

from server.knowledge.domain.anchor_grammar import ANCHOR_ROWS_MAX, anchor_key
from server.knowledge.domain.anchor_rows import (
    AnchorRow,
    anchor_row,
    full_key,
    is_companion,
    tombstones,
    version_after,
    version_ns,
)
from server.knowledge.domain.marks import (
    CLOSE_ORDER,
    Close,
    CloseHow,
    Mark,
    PartChange,
    PartState,
    Place,
    close_parts,
    episode_id,
    open_parts,
    opened_by,
    opening_order,
    raise_parts,
    raises,
    refreshed,
    rekeyed,
    relocated,
)
from server.knowledge.domain.sections import DOCUMENT_KEY, DocSection, changed_keys

RemovalCause = Literal[
    "declaration_removed", "section_removed", "auto_off", "context_changed", "reparsed"
]
ReanchorCause = Literal[
    "section_changed", "context_changed", "auto_off", "declaration_changed", "reparsed"
]

# What resolution decides about a row; a stored row with the same place and all of these
# equal is the same anchor.
_RESOLUTION = (
    "repo_id",
    "resolvable",
    "reason",
    "state",
    "tracks",
    "cited_names",
    "channel",
    "declared_in",
    "kind",
    "declared",
    "glob_class",
    "glob_key",
    "glob_re2",
    "glob_rank",
    "def_kind",
    "start_line",
    "end_line",
)
_PLACE = ("code_namespace", "path", "qualified_name")
# carried from the stored row of the same anchor: its mark and whether it is muted
_CARRIED = ("mark_id", "muted_at", "muted_by")
# what a file anchor tracks: the switches, the section's names and its file decide it
_TRACKING = ("tracks", "cited_names")


@dataclass(frozen=True)
class Wanted:
    """One anchor key the text declares now."""

    anchor_key: str
    section_key: str
    channel: str
    kind: str
    declared: str


class AnchorRowIn(TypedDict):
    """What resolution decided about one anchor."""

    anchor_key: str
    section_key: str
    section_path: list[str]
    section_sha256: str
    channel: str
    declared_in: str
    kind: str
    declared: str
    repo_id: str
    code_namespace: str
    path: str
    qualified_name: str
    start_line: int
    end_line: int
    state: str
    reason: str
    resolvable: int
    tracks: int
    cited_names: list[str]
    glob_class: str
    glob_key: str
    glob_re2: str
    glob_rank: int
    def_kind: str
    head: str  # the indexed head resolution read; '' when none


@dataclass(frozen=True)
class PlanInput:
    identity: Mapping[str, str]  # org, namespace, source_uri, agent, user_id, session_id, actor
    sections: Sequence[DocSection]
    previous_hashes: Mapping[str, str]  # section key -> text hash of the previous record
    previous_scope: tuple[str, ...] | None  # the previous record's repo ids; None: no record
    scope: tuple[str, ...]
    text_changed: bool  # the text differs from the previous record's
    rules_changed: bool  # the rules differ from the previous record's (a first index)
    wanted: Sequence[Wanted]
    stored: Sequence[AnchorRow]  # the document's rows, tombstones included
    anchor_commit: Mapping[str, str]  # code namespace -> the commit re-anchored rows take
    unread: frozenset[str]  # code namespaces of scope repositories the writer cannot read
    # whether the previous record found automatic anchors on an index (None: no record,
    # or one parsed before them), whether they are allowed now, and the sections a
    # marker turns them off in
    previous_auto: bool | None = None
    auto: bool = False
    auto_off_sections: frozenset[str] = frozenset()
    automatic: frozenset[tuple[str, str]] = frozenset()  # (section key, name) candidates
    # the sections a marker turned automatic anchors off in at the previous record; None
    # when its text is not at hand
    previous_off: frozenset[str] | None = frozenset()
    predates_auto: bool = False  # the previous record was parsed before automatic anchors
    # the anchor keys of open parts this write must leave open: a draft's publish closes
    # only the parts its dry run closed; the others keep their rows and follow state
    # unless their declaration or section goes, the scope changes or automatic anchors
    # go off
    held: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Resolve:
    """What to resolve on the index: declarations, and the sections whose automatic
    anchors, per-section rows of document-level files and the names their file anchors
    track are found again."""

    explicit: tuple[Wanted, ...]
    sections: frozenset[str] = frozenset()
    # anchor key -> code namespace of each automatic anchor followed once whose section
    # changed: when the text still names it and it resolves to nothing in its own
    # repository, it stays as a row that says so
    lost: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AnchorPlan:
    rows: tuple[AnchorRow, ...]  # everything one insert writes: new rows, versions, tombstones
    removed: tuple[tuple[AnchorRow, RemovalCause], ...]  # stored rows no longer declared
    reanchored: tuple[tuple[AnchorRow, AnchorRow, ReanchorCause], ...]  # (stored, new)
    live: tuple[AnchorRow, ...]  # every live row after the insert, rewritten or not
    changed_sections: frozenset[str]
    # stored rows whose section only moved under a new key, and the row each became there
    relocated: tuple[tuple[AnchorRow, AnchorRow], ...] = ()
    sections_moved: Mapping[str, str] = field(default_factory=dict)  # old key -> new key
    dropped: int = 0  # rows left out past ANCHOR_ROWS_MAX


def sections_moved(inp: PlanInput) -> dict[str, str]:
    """old key -> new key of each previous section that is gone while its text stands
    unchanged under one new key (`marks.relocated`) and under no other gone key: two gone
    sections of one text would both claim the new one, so neither moved."""
    carried = {s.key for s in inp.sections if s.key in inp.previous_hashes}
    gone = {
        key: text_hash
        for key, text_hash in inp.previous_hashes.items()
        if key != DOCUMENT_KEY and key not in carried
    }
    held = Counter(gone.values())
    return {
        key: moved
        for key, text_hash in gone.items()
        if held[text_hash] == 1 and (moved := relocated(text_hash, inp.sections, carried))
    }


def _changed(inp: PlanInput) -> frozenset[str]:
    """Sections whose text hash moved, and sections the previous record did not have."""
    new = {s.key for s in inp.sections if s.key not in inp.previous_hashes}
    return frozenset(changed_keys(inp.previous_hashes, inp.sections) | new)


def _never_resolved(row: AnchorRow) -> bool:
    return row["qualified_name"] == "*" or not row["anchored_commit"]


def derived(row: AnchorRow) -> bool:
    """A row no declaration names itself: an automatic anchor, or a per-section row of a
    document-level file anchor."""
    return row["channel"] == "automatic" or is_companion(row)


def _parent_key(row: AnchorRow) -> str:
    """The key of the document-level declaration a per-section row belongs to."""
    return anchor_key(DOCUMENT_KEY, "frontmatter", row["declared"])


def _redeclared(inp: PlanInput, live: Mapping[str, AnchorRow]) -> frozenset[str]:
    """Sections whose explicit declarations or auto-anchors-off marker changed: neither
    is part of a section's text hash, and both decide its automatic anchors and the
    names its file anchors track. Every section when the previous record's markers are
    not known."""
    keys = {s.key for s in inp.sections}
    if inp.previous_off is None:
        return frozenset(keys)
    before = {(p["section_key"], k) for k, p in live.items() if not derived(p)}
    now = {(w.section_key, w.anchor_key) for w in inp.wanted}
    touched = {key for key, _ in before ^ now} | (inp.previous_off ^ inp.auto_off_sections)
    return frozenset(touched & keys)


def to_resolve(inp: PlanInput) -> Resolve:
    """The declarations that need the index: new ones, all of them when the scope
    changed, those of a changed section, a document-level container whose sections
    changed (it follows the names they cite), refused ones (this writer may read their
    repository), and, on a text write or once the rules changed, those never resolved
    (a repository's first index resolves what waited for it). A row resolved in a scope
    repository the writer cannot read is never resolved again by them: they cannot see
    whether it still holds, so it is kept as it is. The sections found again: the
    changed ones and those whose declarations or marker changed, every one when the
    scope changed, when automatic anchors are allowed now and the previous record did
    not find them (a switch turned on, or no index was read) or the reverse, or when the
    previous record predates automatic anchors. Otherwise a metadata write in an
    unchanged scope under the same rules resolves nothing."""
    live = {r["anchor_key"]: r for r in inp.stored if r["tombstoned_at"] is None}
    changed = _changed(inp)
    context = inp.previous_scope != inp.scope
    again = inp.predates_auto or inp.previous_auto != inp.auto

    def needs(w: Wanted) -> bool:
        p = live.get(w.anchor_key)
        if p is not None and p["resolvable"] == 1 and p["code_namespace"] in inp.unread:
            return False
        if p is None or context or w.section_key in changed or p["resolvable"] == 0:
            return True
        if w.section_key == DOCUMENT_KEY and p["def_kind"] == "container" and changed:
            return True
        return (inp.text_changed or inp.rules_changed) and _never_resolved(p)

    lost = {
        k: p["code_namespace"]
        for k, p in live.items()
        if p["channel"] == "automatic" and p["section_key"] in changed and not _never_resolved(p)
    }
    if context or again:
        sections = frozenset(s.key for s in inp.sections)
    else:
        sections = changed | _redeclared(inp, live)
    return Resolve(tuple(w for w in inp.wanted if needs(w)), sections, lost)


class _Merge:
    """The rows `plan` decides, gathered in one pass."""

    def __init__(self, inp: PlanInput, need: Resolve, at: datetime) -> None:
        self.inp = inp
        self.at = at
        self.actor = inp.identity["actor"]  # the act that writes every version of the plan
        self.declared = {w.anchor_key for w in inp.wanted}
        self.declared_again = {w.anchor_key for w in need.explicit}
        # every section is found again because the previous record found no automatic
        # anchors: it predates them, they were off, or its writer read no index
        self.refound = inp.predates_auto or (inp.previous_auto is False and inp.auto)
        self.changed = _changed(inp)
        self.context = inp.previous_scope != inp.scope
        self.live = {r["anchor_key"]: r for r in inp.stored if r["tombstoned_at"] is None}
        self.dead = {full_key(r): r for r in inp.stored if r["tombstoned_at"] is not None}
        self.paths = {s.key: list(s.path) for s in inp.sections}
        self.rows: list[AnchorRow] = []
        self.removed: list[tuple[AnchorRow, RemovalCause]] = []
        self.reanchored: list[tuple[AnchorRow, AnchorRow, ReanchorCause]] = []
        self.final: list[AnchorRow] = []
        self.moved = sections_moved(inp)
        self.relocated: list[tuple[AnchorRow, AnchorRow]] = []

    def quiet(self, row: Mapping[str, Any]) -> bool:
        """Whether what this plan changes about `row` comes only from finding every
        section of a record that found no automatic anchors again: a derived row or a
        section file anchor's tracking, not a declaration resolved again, in a section
        whose text and the scope stand."""
        return (
            self.refound
            and row["anchor_key"] not in self.declared_again
            and row["section_key"] not in self.changed
            and not self.context
        )

    def cause(self, r: AnchorRowIn) -> ReanchorCause:
        if r["section_key"] in self.changed:
            return "section_changed"
        if self.context:
            return "context_changed"
        return "reparsed" if self.quiet(r) else "declaration_changed"

    def auto_off(self, section_key: str) -> bool:
        """Whether automatic anchors are off for the section now."""
        off = self.inp.auto_off_sections
        return not self.inp.auto or section_key in off or DOCUMENT_KEY in off

    def tracking_lost(self, r: AnchorRowIn, p: AnchorRow) -> bool:
        """A file anchor that stops tracking because automatic anchors went off: the
        previous record found them, or a marker in its changed section turns them off."""
        key = r["section_key"]
        return (
            r["kind"] == "file"
            and p["tracks"] == 1
            and r["tracks"] == 0
            and self.auto_off(key)
            and (self.inp.previous_auto is True or key in self.changed)
        )

    def commit(self, r: AnchorRowIn) -> str:
        return self.inp.anchor_commit.get(r["code_namespace"], r["head"])

    def resolved_row(self, r: AnchorRowIn, p: AnchorRow | None, version: int) -> AnchorRow:
        """The row `r` becomes, anchored at the head where it was found. A name that
        never resolved keeps the time it started waiting."""
        commit = self.commit(r)
        fresh = r["state"] == "fresh"
        fields: dict[str, Any] = {k: v for k, v in r.items() if k != "head"}
        if p is not None:
            fields |= {k: p.get(k) for k in _CARRIED}
        waiting = r["qualified_name"] == "*"
        since = p["pending_since"] if p is not None and p["qualified_name"] == "*" else None
        return anchor_row(
            self.inp.identity,
            version=version,
            **fields,
            pending_since=(since or self.at) if waiting else None,
            checked_commit=commit,
            checked_path=r["path"],
            anchored_commit=commit if fresh else (p["anchored_commit"] if p else ""),
            anchored_path=r["path"] if fresh else (p["anchored_path"] if p else ""),
            anchored_name=r["qualified_name"] if fresh else (p["anchored_name"] if p else ""),
            checked_at=self.at,
        )

    def insert(self, r: AnchorRowIn, p: AnchorRow | None) -> AnchorRow:
        """A row at a key that holds no live row, past any tombstone of that key."""
        dead = self.dead.get(full_key({**self.inp.identity, **r}))
        version = version_after(dead["version"], self.at) if dead else version_ns(self.at)
        row = self.resolved_row(r, p, version)
        self.rows.append(row)
        self.final.append(row)
        return row

    def merge(self, r: AnchorRowIn) -> None:
        p = self.live.get(r["anchor_key"])
        if p is not None and self.held(r, p):
            self.keep(p, r["section_path"], r["section_sha256"])
            return
        if p is None and (old := self.moved_from(r)) is not None:
            self.relocate(r, old)
            return
        if p is None:
            self.insert(r, None)
            return
        if self.standing(p):
            self.retrack(r, p)
        elif all(p[k] == r[k] for k in _PLACE):  # type: ignore[literal-required]
            self.same_place(r, p)
        elif self.still_cited(r, p):
            self.lost(r, p)
        else:
            self.rows.extend(tombstones([p], self.at, actor=self.actor))
            self.reanchored.append((p, self.insert(r, p), self.cause(r)))

    def moved_from(self, r: AnchorRowIn) -> AnchorRow | None:
        """The live row of the same declaration in the section `r`'s section moved from."""
        old = next((k for k, new in self.moved.items() if new == r["section_key"]), None)
        if old is None:
            return None
        same = ("channel", "kind", "declared", "declared_in")
        return next(
            (
                p
                for p in self.live.values()
                if p["section_key"] == old and all(p[k] == r[k] for k in same)  # type: ignore[literal-required]
            ),
            None,
        )

    def relocate(self, r: AnchorRowIn, p: AnchorRow) -> None:
        """`p` written under `r`'s key in the section it moved to: its follow state, its
        mark and its baselines kept, as the text that describes the code did not change."""
        dead = self.dead.get(full_key({**p, "anchor_key": r["anchor_key"]}))
        row = anchor_row(
            p,
            version=version_after(dead["version"], self.at) if dead else version_ns(self.at),
            anchor_key=r["anchor_key"],
            section_key=r["section_key"],
            section_path=r["section_path"],
            section_sha256=r["section_sha256"],
            actor=self.actor,
        )
        self.rows.extend([*tombstones([p], self.at, actor=self.actor), row])
        self.final.append(row)
        self.relocated.append((p, row))

    def still_cited(self, r: AnchorRowIn, p: AnchorRow) -> bool:
        """Whether `p` was followed once and its changed section still declares it, while
        the definition is gone or no longer one."""
        return (
            r["section_key"] in self.changed
            and p["qualified_name"] != "*"
            and r["resolvable"] == 1
            and r["reason"] in ("not_found", "ambiguous")
        )

    def standing(self, p: AnchorRow) -> bool:
        """Whether `p` is found again only because its section is: followed once, in a
        section whose text and the scope stand, its declaration still there and not
        resolved again. Its place and follow state are the follow leg's (FR-12a)."""
        if is_companion(p) and not self.parent_kept(p):
            return False
        return (
            not _never_resolved(p)
            and p["section_key"] not in self.changed
            and not self.context
            and p["anchor_key"] not in self.declared_again
        )

    def retrack(self, r: AnchorRowIn, p: AnchorRow) -> None:
        """`p`, standing, kept with its place, follow state and mark. A file anchor takes
        the names it tracks now when resolution read its file where it is, or none where
        automatic anchors are off; its fingerprint is of the lines naming them, so its
        baseline is owed again, taken at its anchored commit. Only tracking that
        automatic anchors turned off closes its part."""
        here = r["state"] == "fresh" and all(p[k] == r[k] for k in _PLACE)  # type: ignore[literal-required]
        tracking = {k: r[k] for k in _TRACKING}  # type: ignore[literal-required]
        same = all(p[k] == v for k, v in tracking.items())  # type: ignore[literal-required]
        if p["kind"] != "file" or same or not (here or self.auto_off(r["section_key"])):
            self.keep(p, r["section_path"], r["section_sha256"])
            return
        row = anchor_row(
            p,
            version=version_after(p["version"], self.at),
            actor=self.actor,
            section_path=r["section_path"],
            section_sha256=r["section_sha256"],
            fingerprint_version="",
            **tracking,
        )
        self.rows.append(row)
        self.final.append(row)
        if self.tracking_lost(r, p):
            self.reanchored.append((p, row, "auto_off"))

    def held(self, r: AnchorRowIn, p: AnchorRow) -> bool:
        """Whether `p` holds an open part the write leaves open, which no resolution
        re-anchors: the text that changed was written before the change it marks."""
        return (
            r["anchor_key"] in self.inp.held and not self.context and not self.tracking_lost(r, p)
        )

    def same_place(self, r: AnchorRowIn, p: AnchorRow) -> None:
        equal = all(p[k] == r[k] for k in _RESOLUTION)  # type: ignore[literal-required]
        if r["section_key"] in self.changed or not equal:
            row = self.resolved_row(r, p, version_after(p["version"], self.at))
            self.rows.append(row)
            self.final.append(row)
            cause = "auto_off" if self.tracking_lost(r, p) else self.cause(r)
            self.reanchored.append((p, row, cause))
        else:
            self.keep(p, r["section_path"], r["section_sha256"])

    def lost(self, r: AnchorRowIn, p: AnchorRow) -> None:
        """A followed anchor the changed section still declares, now with no definition:
        it keeps its place and follow state, and says what is wrong. Its commit is its own
        repository's: `r` may sit in another one, or in none."""
        commit = self.inp.anchor_commit.get(p["code_namespace"], p["checked_commit"])
        fields: dict[str, Any] = {
            "section_path": r["section_path"],
            "section_sha256": r["section_sha256"],
            "checked_commit": commit,
            "reason": r["reason"],
            "checked_at": self.at,
            "actor": self.actor,
        }
        if p["muted_at"] is None:
            ambiguous = r["reason"] == "ambiguous"
            fields["state"] = "unresolved" if ambiguous else "missing"
            fields["changed_since"] = "" if ambiguous else commit
        row = anchor_row(p, version=version_after(p["version"], self.at), **fields)
        self.rows.append(row)
        self.final.append(row)
        self.reanchored.append((p, row, "section_changed"))

    def keep(self, p: AnchorRow, section_path: list[str], section_sha256: str) -> None:
        """A row left as it is; a renamed heading versions only its section path."""
        if p["section_path"] == section_path and p["section_sha256"] == section_sha256:
            self.final.append(p)
            return
        row = anchor_row(
            p,
            version=version_after(p["version"], self.at),
            actor=self.actor,
            section_path=section_path,
            section_sha256=section_sha256,
        )
        self.rows.append(row)
        self.final.append(row)

    def removal(self, p: AnchorRow) -> RemovalCause:
        key = p["section_key"]
        if key != DOCUMENT_KEY and key not in self.paths:
            return "section_removed"
        if derived(p) and self.quiet(p):
            return "reparsed"
        if derived(p) and self.auto_off(key):
            return "auto_off"
        if is_companion(p) and self.standing(p):
            return "reparsed"  # its section's names no longer cite its file's
        return "context_changed" if self.context else "declaration_removed"

    def derived_kept(self, p: AnchorRow, need: Resolve) -> bool:
        """Whether a derived row stays as it is: its section stands, a per-section row's
        declaration is still there and not resolved again (then its rows come from this
        resolution), and its section is not found again; or, while automatic anchors are
        on there, an automatic anchor its standing section still names (the follow leg
        keeps its state), or a row in a repository the writer cannot read whose section
        is unchanged or, for an automatic anchor, still names it: they cannot tell
        whether it still resolves, as for a declaration of that repository."""
        key = p["section_key"]
        companion = is_companion(p)
        if key not in self.paths or (companion and not self.parent_kept(p)):
            return False
        if key not in need.sections:
            return True
        if self.auto_off(key):
            return False
        named = p["channel"] == "automatic" and (key, p["declared"]) in self.inp.automatic
        if p["code_namespace"] in self.inp.unread:
            return companion or key not in self.changed or named
        return named and self.standing(p)

    def parent_kept(self, p: AnchorRow) -> bool:
        """Whether a per-section row's document-level declaration is still there and not
        resolved again."""
        parent = _parent_key(p)
        return parent in self.declared and parent not in self.declared_again


def _bounded(
    resolved: Sequence[AnchorRowIn], room: int, order: Mapping[str, int]
) -> list[AnchorRowIn]:
    """`resolved` within `room` rows: past it, per-section rows of document-level files
    go first, then automatic anchors, the last sections' first and a section's last
    names first; declarations stay."""
    over = len(resolved) - room
    if over <= 0:
        return list(resolved)

    def last_first(i: int) -> tuple[int, int, int]:
        r = resolved[i]
        return (0 if r["channel"] == "automatic" else 1, order.get(r["section_key"], 0), i)

    droppable = [
        i for i, r in enumerate(resolved) if r["channel"] == "automatic" or is_companion(r)
    ]
    dropped = set(sorted(droppable, key=last_first, reverse=True)[:over])
    return [r for i, r in enumerate(resolved) if i not in dropped]


def plan(
    inp: PlanInput, need: Resolve, resolved: Sequence[AnchorRowIn], *, at: datetime
) -> AnchorPlan:
    """The rows one insert writes for the new revision. `resolved` holds a row for every
    declaration `need` (`to_resolve(inp)`) names and the automatic, per-section and
    section file anchor rows of the sections it names. Declarations not resolved again
    keep their rows (a heading rename versions only the section path), as do the derived
    rows of sections not found again and the followed rows of found-again sections whose
    text and scope stand (`standing`); stored rows no longer declared are tombstoned with
    their cause. At most ANCHOR_ROWS_MAX rows stay live (`dropped` counts the derived
    rows left out)."""
    m = _Merge(inp, need, at)
    section_hashes = {s.key: s.text_hash for s in inp.sections}
    wanted = {w.anchor_key: w for w in inp.wanted}
    fresh = {r["anchor_key"] for r in resolved}
    kept = [
        p
        for k, p in m.live.items()
        if k not in fresh and (k in wanted or (derived(p) and m.derived_kept(p, need)))
    ]
    order = {s.key: i for i, s in enumerate(inp.sections)}
    bounded = _bounded(resolved, ANCHOR_ROWS_MAX - len(kept), order)
    for r in bounded:
        m.merge(r)
    resolved_keys = {r["anchor_key"] for r in bounded} | {
        old["anchor_key"] for old, _ in m.relocated
    }
    kept_keys = {p["anchor_key"] for p in kept}
    for key, p in m.live.items():
        if key in resolved_keys:
            continue
        if key not in kept_keys:
            cause = m.removal(p)
            m.rows.extend(tombstones([p], at, actor=m.actor))
            m.removed.append((p, cause))
            continue
        w = wanted.get(key)
        section_key = w.section_key if w is not None else p["section_key"]
        m.keep(p, m.paths.get(section_key, []), section_hashes.get(section_key, ""))
    return AnchorPlan(
        tuple(m.rows),
        tuple(m.removed),
        tuple(m.reanchored),
        tuple(m.final),
        m.changed,
        tuple(m.relocated),
        m.moved,
        len(resolved) - len(bounded),
    )


@dataclass(frozen=True)
class MarkPlanInput:
    org: str
    namespace: str
    source_uri: str
    anchor_plan: AnchorPlan  # `plan`'s decisions for this write
    sections_after: Sequence[DocSection]  # the new text's sections
    previous_tokens: Mapping[str, str]  # section key -> token hash of the previous record
    open_marks: Sequence[Mark]  # the document's open marks, of both causes
    anchor_commit: Mapping[str, str]  # the map `plan` used
    close: Close  # how a text or anchor change is attributed
    deleted: bool = False
    doc_version: int = 0  # the published row's version: a write-path open's row version
    # how a close by automatic anchors turned off is attributed: the switch's setter
    auto_close: Close | None = None
    replaced: bool = False  # a live document replaces this one: no part opens
    # the part keys a changed text does not close (`PlanInput.held`): a removed
    # declaration of one closes `anchor_changed`
    held: frozenset[str] = frozenset()


@dataclass(frozen=True)
class MarkPlan:
    changes: list[tuple[Mark | None, Mark]]  # (the open mark read or None, its new version)
    anchors: list[AnchorRow]  # `anchor_plan.rows`, each live row naming its open mark
    opens: bool = False  # the write would open a part (none opened when `replaced`)


_LOST = ("missing", "unresolved")
_AS_CLOSE: dict[RemovalCause, CloseHow] = {
    "section_removed": "section_removed",
    "auto_off": "auto_anchors_off",
}


class _Closes:
    """The part keys this write closes, each under its highest-precedence close."""

    def __init__(self) -> None:
        self.how: dict[str, CloseHow] = {}
        self.format_only: set[str] = set()

    def add(self, key: str, how: CloseHow) -> None:
        held = self.how.get(key)
        if held is None or CLOSE_ORDER.index(how) < CLOSE_ORDER.index(held):
            self.how[key] = how

    def apply(self, mark: Mark, close: Close, auto_close: Close) -> Mark:
        """`mark` with its listed parts closed, lowest precedence first, so a mark this
        write closes records its highest-precedence close; a part automatic anchors
        turned off closes as `auto_close`."""
        for how in reversed(CLOSE_ORDER):
            keys = {k for k, h in self.how.items() if h == how}
            base = auto_close if how == "auto_anchors_off" else close
            for fmt in (False, True):
                group = {k for k in keys if (k in self.format_only) == fmt}
                if group:
                    one = replace(base, how=how, format_only=fmt)
                    mark = close_parts(mark, group, one) or mark
        return mark


def _place(row: AnchorRow) -> Place:
    return Place(
        path=row["anchored_path"] or row["path"],
        name=row["anchored_name"] or row["qualified_name"],
        start_line=row["start_line"],
        end_line=row["end_line"],
    )


class _MarkPlanner:
    def __init__(self, inp: MarkPlanInput, at: datetime) -> None:
        self.inp = inp
        self.at = at
        self.after = {s.key: s for s in inp.sections_after}
        self.closes = _Closes()
        self.opens: dict[str, list[PartChange]] = defaultdict(list)
        self.open_keys = {p["key"] for m in inp.open_marks for p in open_parts(m)}

    def close_changed(self, row: AnchorRow, otherwise: CloseHow) -> None:
        """`text_changed` when the row's section text changed (format only when its
        visible words did not), else `otherwise`; a held part never closes
        `text_changed`: the text that changed did not address it."""
        sec = self.after.get(row["section_key"])
        if row["anchor_key"] in self.inp.held:
            self.closes.add(
                row["anchor_key"], "anchor_changed" if otherwise == "text_changed" else otherwise
            )
            return
        if sec is None or sec.text_hash == row["section_sha256"]:
            self.closes.add(row["anchor_key"], otherwise)
            return
        self.closes.add(row["anchor_key"], "text_changed")
        if sec.token_sha256 and sec.token_sha256 == self.inp.previous_tokens.get(sec.key):
            self.closes.format_only.add(row["anchor_key"])

    def removed(self, row: AnchorRow, cause: RemovalCause) -> None:
        if cause == "reparsed":
            return
        if cause in ("section_removed", "auto_off"):
            self.closes.add(row["anchor_key"], _AS_CLOSE[cause])
        else:
            other: CloseHow = "scope_changed" if cause == "context_changed" else "anchor_changed"
            self.close_changed(row, other)

    def reanchored(self, s: AnchorRow, n: AnchorRow, cause: ReanchorCause) -> None:
        if cause == "reparsed":
            return
        lost = n["state"] in _LOST and n["anchor_key"] == s["anchor_key"]
        if cause == "section_changed" and lost:
            self.still_cited(n)
        elif cause == "section_changed":
            self.close_changed(s, "text_changed")
        elif cause == "auto_off":
            self.closes.add(s["anchor_key"], "auto_anchors_off")
        else:
            self.closes.add(
                s["anchor_key"],
                "anchor_changed" if cause == "declaration_changed" else "scope_changed",
            )

    def still_cited(self, n: AnchorRow) -> None:
        """A followed anchor the changed text still cites, now resolving to nothing: its
        open part stays open, or one opens."""
        eligible = raises(
            kind=n["kind"],
            tracks=bool(n["tracks"]),
            state=n["state"],
            muted=n["muted_at"] is not None,
            resolvable=bool(n["resolvable"]),
            companion=is_companion(n),
        )
        if n["anchor_key"] in self.open_keys or not eligible:
            return
        self.opens[n["section_key"]].append(
            PartChange(
                key=n["anchor_key"],
                kind=n["kind"],
                channel=n["channel"],
                declared=n["declared"],
                declared_in=n["declared_in"],
                state=cast(PartState, n["state"]),
                change_kind="",
                commit=self.inp.anchor_commit.get(n["code_namespace"], n["checked_commit"]),
                author="",
                place=None,
                was=_place(n),
                anchored_commit=n["anchored_commit"],
                repo_id=n["repo_id"],
                code_namespace=n["code_namespace"],
                def_kind=n["def_kind"],
                row_version=self.inp.doc_version,
            )
        )

    def closed(self, m: Mark, rekey: Mapping[str, str]) -> Mark:
        """`m` after this write's closes: every part on a delete or a removed section; a
        section that only moved takes its new key."""
        moved = self.inp.anchor_plan.sections_moved
        if self.inp.deleted:
            return (
                close_parts(m, self.open_keys, replace(self.inp.close, how="document_deleted")) or m
            )
        if m.section_key != DOCUMENT_KEY and m.section_key not in self.after:
            if m.section_key not in moved:
                return (
                    close_parts(m, self.open_keys, replace(self.inp.close, how="section_removed"))
                    or m
                )
            m = replace(rekeyed(m, rekey), section_key=moved[m.section_key], changed_at=self.at)
        return self.closes.apply(m, self.inp.close, self.inp.auto_close or self.inp.close)

    def raised(self, m: Mark | None, section_key: str) -> Mark | None:
        """`m` (or a new episode) with the parts this write opens in the section."""
        changes = opening_order(self.opens.pop(section_key, []), {})
        if not changes:
            return None
        i, sec = self.inp, self.after.get(section_key)
        return raise_parts(
            m,
            changes,
            namespace=i.namespace,
            source_uri=i.source_uri,
            cause="code",
            section_key=section_key,
            section_path=tuple(sec.path) if sec else (),
            section_sha256=sec.text_hash if sec else "",
            at=self.at,
            mark_id=episode_id(
                i.org, i.namespace, i.source_uri, section_key, "code", opened_by(changes[0])
            ),
        )

    def refreshed(self, m: Mark) -> Mark:
        sec = self.after.get(m.section_key)
        if not m.open or sec is None:
            return m
        return (
            refreshed(m, section_path=tuple(sec.path), section_sha256=sec.text_hash, at=self.at)
            or m
        )


def plan_marks(inp: MarkPlanInput, *, at: datetime) -> MarkPlan:
    """The mark versions a write makes from `plan`'s decisions: a removed or re-anchored
    anchor closes its part (`text_changed` when its section's text changed), a removed
    section or a deleted document closes every part of its marks, a section that only
    moved takes its marks along, and an anchor the changed text still cites that now
    resolves to nothing opens a part in its section's code mark (a source mark takes no
    code part), unless a live document replaces this one. At most one version per mark."""
    pl = _MarkPlanner(inp, at)
    p = inp.anchor_plan
    if not inp.deleted:
        for row, removal in p.removed:
            pl.removed(row, removal)
        for s, n, reanchor in p.reanchored:
            pl.reanchored(s, n, reanchor)
    opens = bool(pl.opens)
    if inp.replaced:
        pl.opens.clear()
    rekey = {old["anchor_key"]: new["anchor_key"] for old, new in p.relocated}
    changes: list[tuple[Mark | None, Mark]] = []
    for before in sorted(inp.open_marks, key=lambda m: m.section_key):
        after = pl.closed(before, rekey)
        if after.open and after.cause == "code":
            after = pl.raised(after, after.section_key) or after
        after = pl.refreshed(after)
        if after != before:
            changes.append((before, after))
    for section_key in sorted(pl.opens):
        if (new := pl.raised(None, section_key)) is not None:
            changes.append((None, new))
    return MarkPlan(
        changes, _with_marks(p.rows, [m for _, m in changes], inp.open_marks), opens=opens
    )


def _with_marks(
    rows: Sequence[AnchorRow], changed: Sequence[Mark], read: Sequence[Mark]
) -> list[AnchorRow]:
    """`rows` with each live row's `mark_id` the open mark holding its part ('' when
    none): a closed part's row stops naming its mark."""
    after = {m.mark_id: m for m in read} | {m.mark_id: m for m in changed}
    holder = {p["key"]: m.mark_id for m in after.values() if m.open for p in open_parts(m)}
    return [
        r
        if r["tombstoned_at"] is not None
        else anchor_row(r, version=r["version"], mark_id=holder.get(r["anchor_key"], ""))
        for r in rows
    ]
