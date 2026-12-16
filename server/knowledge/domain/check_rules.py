"""The document check's codes, bounds and pure rules: how a finding's places page, how a
repository's closed marks fold into its flag precision, what a parse measures of a
text's size, and what a checkout's text may be checked as.

Pure: no I/O.
"""

from __future__ import annotations

import base64
import binascii
import json
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from server.knowledge.domain.sections import DocSection

# The document check's codes, in the order a report lists them.
CODES: tuple[str, ...] = (
    "anchor_broken",
    "anchor_invalid",
    "document_link_broken",
    "derived_from_gone",
    "anchor_precision_low",
    "near_duplicate_sections",
    "document_over_budget",
    "section_over_budget",
)
# The codes a check counts unless told otherwise: what a writer can fix in a declaration
# or a link. The content codes are judgements a team tunes.
LINK_AND_ANCHOR_CODES = (
    "anchor_broken",
    "anchor_invalid",
    "derived_from_gone",
    "document_link_broken",
)
# The codes a checkout's texts are checked for (`check_texts`): a text sent from a branch
# has no built-from edges, marks or embeddings stored.
CHECKOUT_CODES = ("anchor_invalid", "anchor_broken", "document_link_broken")
# The stored write warnings anchor_invalid reports; a glob or symbol that resolves to
# nothing is anchor_broken's, from the anchor's current state.
INVALID_WARNINGS = frozenset(
    {"bad_syntax", "no_repository_scope", "limit_exceeded", "repository_unknown"}
)
# The reasons that leave a missing or unresolved anchor out of anchor_broken: no indexed
# head to resolve at (a scope with no repository, or one not indexed yet), or a repository
# its writer cannot read, which anchor_invalid reports from the write's warning.
NOT_BROKEN_REASONS = ("repository_unknown", "not_indexed", "no_repository_scope")
CHECK_TEXTS_MAX = 50  # not a setting: the wire's bound on one call's texts
CHECK_TEXTS_BYTES_MAX = 1_048_576  # not a setting: UTF-8 bytes of one call's texts
REPO_PATH_CHARS_MAX = 1_024  # not a setting: the wire's bound on one text's path
# The Unicode categories no repo_path holds: control characters, lone surrogates, and the
# line and paragraph separators, which would split the line that prints the path. A
# no-break space or a joiner can be part of a file name.
_REFUSED_IN_PATH = frozenset({"Cc", "Cs", "Zl", "Zp"})
# The parse version from which a parse record holds its links (`md_links`): an older record
# is not checked for them, never read as clean.
LINKS_SINCE_PARSE_VERSION = 4
# The parse version from which a parse record holds the text's sizes (`content_bytes`,
# `section_bytes`): an older record is not measured, never read as within budget.
BYTES_SINCE_PARSE_VERSION = 6
# The owners (`text_owner.TextOwner.kind`) whose documents the budgets measure: written as
# text in Loom, or a repository's file. Ingested files and synced pages are not measured.
OWNERS_MEASURED = frozenset({"loom", "repository"})
DOCUMENT_BUDGET_BYTES = 32_768  # not a setting: the default; a call sets its own
SECTION_BUDGET_BYTES = 8_192  # not a setting: the default; a call sets its own
ROWS_MAX = 10_000  # not a setting: problem rows one rule reads per call
CROSS_LINKS_MAX = 5_000  # not a setting: knowledge: links to other namespaces read per call
# A key's address may take about 3,000 UTF-8 bytes of a cursor; the rest of a key is a
# number, an anchor key or an edge id.
# not a setting: the wire's bound on `sample_cursor`
CURSOR_CHARS_MAX = 4_096
PRECISION_WINDOW_DAYS = 30  # not a setting: the 30 days anchor_precision_low's wording states
# not a setting: below this many closes by a text change or a confirm, a kind is not judged
PRECISION_MIN_CLOSED = 10
PRECISION_LOW = 0.5
# A text or anchor change fixes a mark, guarded or not; one that changed no visible word
# is a `format_only` close, reported apart.
TEXT_CLOSES = frozenset({"text_changed", "anchor_changed"})
# A removed section fixes the parts of these states: their code is gone.
GONE_STATES = frozenset({"missing", "unresolved"})
# Closes that say the alarm was not worth a change: a confirm, or turning automatic anchors off.
CONFIRM_CLOSES = frozenset({"confirmed", "auto_anchors_off"})
_JUDGED_STATES = frozenset({"changed", "missing", "unresolved", "moved"})
_CHANGE_KINDS = frozenset({"signature", "body"})

Key = tuple[str | int, ...]


@dataclass(frozen=True)
class Budgets:
    """The sizes, in UTF-8 bytes, above which a document or a section is reported."""

    document_bytes: int = DOCUMENT_BUDGET_BYTES
    section_bytes: int = SECTION_BUDGET_BYTES


DEFAULT_BUDGETS = Budgets()


@dataclass(frozen=True)
class Place:
    """One place a finding names, before its section is named."""

    source_uri: str
    key: Key  # the rule's full order key; a page resumes after it
    detail: str
    section_key: str = ""  # named through the parse record's sections
    address: str | None = None  # set when the rule holds the address already
    section_path: tuple[str, ...] = ()  # the address when the record lacks the key
    line: int = 0
    group: int = 0  # near_duplicate_sections: places of one group are near-identical
    boilerplate: bool = False  # the group is shared boilerplate: listed, never counted


class CursorError(ValueError):
    """A sample cursor this finding did not answer."""


# not a setting: an integer key is an ordinal or an index, bound as a UInt32 where SQL reads it
KEY_INT_MAX = 2**32 - 1


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def encode_cursor(code: str, version: int, key: Key) -> str | None:
    """The cursor that resumes `code`'s places after `key`; None when it would pass
    CURSOR_CHARS_MAX characters. Only a document address can make it that long: a cut key
    would resume at or before the page it ends and repeat it forever."""
    text = _b64(json.dumps([code, version, list(key)], separators=(",", ":"), ensure_ascii=False))
    return text if len(text) <= CURSOR_CHARS_MAX else None


def decode_cursor(cursor: str, *, code: str, version: int) -> Key:
    """The key `cursor` resumes after; CursorError for another code, another rule version
    or text that is not a cursor, an integer key outside 0..2**32-1 included."""
    try:
        found = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, UnicodeDecodeError, ValueError) as e:
        raise CursorError("not a sample cursor") from e
    if not (isinstance(found, list) and len(found) == 3 and isinstance(found[2], list)):
        raise CursorError("not a sample cursor")
    if found[0] != code or found[1] != version:
        raise CursorError("a cursor of another finding")
    key = found[2]
    if not all(isinstance(k, str) or (type(k) is int and 0 <= k <= KEY_INT_MAX) for k in key):
        raise CursorError("not a sample cursor")
    return tuple(key)


def page(
    places: Sequence[Place], *, limit: int, whole_groups: bool = False
) -> tuple[list[Place], Key | None]:
    """The first `limit` places in key order, and the key of the last one listed when more
    remain (None when they are all listed, or none is). With `whole_groups`, a group is
    never split: the page ends before a group that would not fit, and a first group larger
    than `limit` is listed alone, whole."""
    ordered = sorted(places, key=lambda p: p.key)
    listed = ordered[:limit]
    if (
        whole_groups
        and listed
        and len(ordered) > limit
        and ordered[limit].group == listed[-1].group
    ):
        group = listed[-1].group
        whole = [p for p in listed if p.group != group]
        if not whole:  # the first group alone is larger than a page
            whole = [p for p in ordered if p.group == group]
        listed = whole
    return listed, listed[-1].key if len(ordered) > len(listed) and listed else None


def broken(anchor: Mapping[str, object]) -> bool:
    """Whether a live anchor row is anchor_broken's: missing or unresolved at the indexed
    head, unmuted, and for none of `NOT_BROKEN_REASONS`. A pending name is neither."""
    return (
        anchor["state"] in ("missing", "unresolved")
        and anchor["reason"] not in NOT_BROKEN_REASONS
        and anchor["muted_at"] is None
    )


def repo_path_problem(path: str) -> str:
    """Why `path` is not a file's path from a repository's root, written with /; '' when
    it is one. `CheckTextIn` bounds its length."""
    if any(unicodedata.category(c) in _REFUSED_IN_PATH for c in path):
        return "repo_path holds a control character, a line separator or a lone surrogate"
    parts = path.split("/")
    if path.startswith("/") or "\\" in path or ".." in parts or "" in parts or "." in parts:
        return "repo_path is a path from the repository root, written with / and without .."
    return ""


def utf8_bytes(text: str) -> int:
    """The UTF-8 bytes of `text`. A lone surrogate counts as the 3 bytes it encodes to."""
    return len(text.encode("utf-8", "surrogatepass"))


def sizes(text: str, sections: Sequence[DocSection]) -> tuple[int, list[int]]:
    """The UTF-8 bytes of `text`, and of each section's body (`text[start:end]`), in the
    order of `sections` (`utf8_bytes`)."""
    return utf8_bytes(text), [utf8_bytes(text[s.start : s.end]) for s in sections]


@dataclass(frozen=True)
class PartCount:
    """Closed code parts of one repository in the window, of one kind and close."""

    channel: str
    state: str  # the part's state when it closed
    change_kind: str
    def_kind: str
    how: str
    closer: str
    format_only: int
    closed: int


Dimension = Literal["channel", "state", "change_kind", "def_kind", "closer"]


@dataclass
class Bucket:
    """The closes of one kind: by a text or anchor change, by a confirm, text closes that
    changed no visible word, parts the code returned to before they closed, and the rest
    (replaced, deleted, moved, a section removed over a changed part)."""

    dimension: Dimension
    value: str
    by_text: int = 0
    by_confirm: int = 0
    format_only: int = 0
    returned: int = 0
    other: int = 0

    def judged(self) -> int:
        return self.by_text + self.by_confirm

    def precision(self) -> float | None:
        """by_text / (by_text + by_confirm); None under PRECISION_MIN_CLOSED such closes."""
        n = self.judged()
        return self.by_text / n if n >= PRECISION_MIN_CLOSED else None

    def low(self) -> bool:
        p = self.precision()
        return p is not None and p < PRECISION_LOW


@dataclass
class PrecisionFold:
    """A repository's closes in the window by kind, its confirms by who made them, and its
    open parts older than the window (never closed, so never judged)."""

    buckets: dict[tuple[Dimension, str], Bucket] = field(default_factory=dict)
    confirms: int = 0
    by_person: int = 0
    by_agent: int = 0
    open_old: int = 0

    def bucket(self, dimension: Dimension, value: str) -> Bucket:
        return self.buckets.setdefault((dimension, value), Bucket(dimension, value))


def _outcome(row: PartCount) -> str:
    if row.how in TEXT_CLOSES:
        return "format_only" if row.format_only else "by_text"
    if row.how == "section_removed" and row.state in GONE_STATES:
        return "by_text"
    return "by_confirm" if row.how in CONFIRM_CLOSES else "other"


def precision(rows: Iterable[PartCount], *, open_old: int = 0) -> PrecisionFold:
    """Fold a repository's closed parts. A part the code had returned to when it closed is
    counted as `returned` of its channel and enters no ratio, whatever closed it. A moved
    part counts under its state alone. A confirm counts by who confirmed: an agent (a
    person through the CLI without a terminal is stored as one) or a person."""
    fold = PrecisionFold(open_old=open_old)
    for row in rows:
        if row.how in CONFIRM_CLOSES:
            fold.confirms += row.closed
            fold.by_agent += row.closed if row.closer == "agent" else 0
            fold.by_person += row.closed if row.closer == "person" else 0
        if row.state == "returned":
            fold.bucket("channel", row.channel).returned += row.closed
            continue
        if row.state not in _JUDGED_STATES:
            continue
        kinds: list[tuple[Dimension, str]] = [("state", row.state)]
        if row.state != "moved":
            kinds += [("channel", row.channel), ("closer", row.closer)]
            kinds += [("def_kind", row.def_kind)] if row.def_kind else []
            if row.state == "changed" and row.change_kind in _CHANGE_KINDS:
                kinds.append(("change_kind", row.change_kind))
        outcome = _outcome(row)
        for dimension, value in kinds:
            b = fold.bucket(dimension, value)
            setattr(b, outcome, getattr(b, outcome) + row.closed)
    return fold


def low_buckets(fold: PrecisionFold) -> list[Bucket]:
    """The channels and change kinds judged below PRECISION_LOW, in a stable order."""
    return sorted(
        (b for b in fold.buckets.values() if b.dimension in ("channel", "change_kind") and b.low()),
        key=lambda b: (b.dimension, b.value),
    )


_REMEDIES = {
    ("channel", "automatic"): "Turn automatic anchors down for this repository: "
    "code.repo.set_documents with auto_anchors: false, or the noisy paths in "
    "auto_anchor_exclude; per namespace document_auto_anchors: false; per document "
    "auto_anchors: false or loom-auto-anchors: false; per section "
    "<!-- loom:auto-anchors off -->.",
    ("change_kind", "body"): 'Set body_marks: "label" with code.repo.set_documents: '
    "body-only changes are then listed and labelled without demoting, and removal and "
    "signature marks keep demoting.",
    ("change_kind", "signature"): "Read the notes of the confirmed signature marks: when a "
    "parameter the section never names keeps changing, anchor the symbol the section "
    "describes rather than its file.",
}
_EXPLICIT = (
    "These anchors are explicit: narrow a file anchor to the symbols the section describes "
    "(covers: path#Name), or remove declarations that do not describe the code."
)


def remedy_for(dimension: str, value: str) -> str:
    """The switch that turns a noisy kind down: automatic anchors for that channel,
    body_marks for body changes; an explicit channel is fixed in its declarations."""
    return _REMEDIES.get((dimension, value), _EXPLICIT)
