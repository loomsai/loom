"""The document check of knowledge.inspect: anchors that resolve to nothing, anchor
declarations a write could not use, Markdown links to Loom documents that do not exist for
the caller, built-from sources that are gone, repositories whose marks were mostly
confirmed rather than fixed, near-duplicate sections of different documents, and
documents and sections over their size budgets.

Every rule reads what is stored: anchor rows, parse records (their warnings, links, sizes
and section hashes), built-from edges, mark events and the chunks' stored embeddings. No
statement returns a document's text and no model is called. A rule whose read fails is
skipped by name, never reported clean; a store that is down fails the call. Links are
trusted only in a record at `LINKS_SINCE_PARSE_VERSION` or later, sizes at
`BYTES_SINCE_PARSE_VERSION`: a document whose record is older or behind its text is
counted as not checked. The content rules (near duplicates, budgets) leave out a document
with `check: false` or `loom-check: false`.

`check_texts` checks a checkout's Markdown instead: it parses each text it is sent as the
repository mirror would (`anchoring.dry_run`), over the document stored at its address
(whose text it reads), against the trunk's code index and the documents stored now, and
stores nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import timedelta

from server.code.app import memory_links
from server.code.app.repo_scope import Repository, repositories_by_id
from server.code.domain.index.repo_documents import KIND_TAG, repo_document_of, selector
from server.code.domain.index.repo_documents import address as repo_address
from server.core.background import bounded_gather, gather_or_cancel
from server.core.datetimes import utc_now
from server.core.errors import BACKEND_NOT_NOW
from server.identity.app.report_rules import RuleContract
from server.knowledge.api.models_inspect import (
    CheckTextAnchor,
    CheckTextIn,
    CheckTextLink,
    CheckTextResult,
    CheckTextWarning,
    ConfirmShares,
    DocumentFinding,
    FindingSection,
    LowPrecision,
    PrecisionBucket,
    RepoPrecision,
)
from server.knowledge.app import link_targets, marks_read, near_duplicates
from server.knowledge.app.anchor_views import anchor_out, visible_in_text_order
from server.knowledge.app.anchoring import (
    DryRun,
    WaveReads,
    automatic_allowed,
    decode_warnings,
    dry_run,
)
from server.knowledge.app.code_readers import CodeReaders, readable_repo
from server.knowledge.app.link_targets import Address
from server.knowledge.domain import check_rules as rules
from server.knowledge.domain.anchor_grammar import AnchorWarning
from server.knowledge.domain.check_rules import Budgets, Key, Place
from server.knowledge.domain.mark_notes import warning_text
from server.knowledge.domain.md_links import LINKS_MAX, DocLink
from server.knowledge.domain.near_duplicates import BOILERPLATE_LISTED, Group, Node, partners
from server.knowledge.domain.section_split import SEPARATOR
from server.knowledge.domain.sections import DOCUMENT_KEY, SectionLookup, from_record
from server.knowledge.domain.sources import json_object
from server.knowledge.domain.text_owner import text_owner
from server.knowledge.store import document_anchors, document_links, document_marks
from server.knowledge.store import document_parses as parses
from server.knowledge.store.documents import DocumentRow, carry_sticky, get_many_by_uris
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

SOURCE_OP = "knowledge.inspect"
_ONE_DOCUMENT = "a report of one document does not judge a repository"
_REPOS_MAX = parses.REPOS_OF_NAMESPACES_MAX


@dataclass(frozen=True)
class Check:
    contract: RuleContract
    detail: str
    remedy: str
    refs: list[str]


CHECKS: dict[str, Check] = {
    "anchor_broken": Check(
        RuleContract(
            "contract_violation",
            1,
            exceptions="A muted anchor (confirmed while missing or unresolved), a backticked "
            "name that never resolved (it waits out the pending window with no finding), an "
            "anchor declared for a repository its writer cannot read or one with no "
            "repository (reported as anchor_invalid) and one in a repository not indexed "
            "yet are left out.",
            uncertainty="An anchor is judged at the commit the anchor worker last checked.",
        ),
        "Anchors that resolve to nothing at the indexed head: a file or glob that matches no "
        "file, a symbol whose definition is gone (missing), or a name with no definition or "
        "several (unresolved).",
        "Edit the anchor in the text (the frontmatter entry, the loom:covers marker or the "
        "backticked name) to name code that exists, or remove it; or confirm the section with "
        "knowledge.update_metadata confirm, which mutes the anchor until its declaration "
        "changes.",
        [
            "knowledge.update_metadata",
            "confirm",
            "covers",
            "<!-- loom:covers -->",
            "missing",
            "unresolved",
        ],
    ),
    "anchor_invalid": Check(
        RuleContract(
            "contract_violation",
            1,
            exceptions="A glob or file that matches nothing is reported as anchor_broken, "
            "from the anchor's current state.",
        ),
        "Anchor declarations a write could not use, as it answered them in anchor_warnings: "
        "a malformed entry, anchors without a repository scope, more than 500 explicit "
        "anchors or 8 globs without a directory prefix, or a repository that is unknown or "
        "that the writer cannot read.",
        "Fix the entry in the text; give the document a repository with loom-repo "
        "frontmatter, a repo:<id> tag or its namespace's document_repo; a "
        "repository_unknown anchor resolves once someone who can read the repository "
        "writes the document.",
        [
            "anchor_warnings",
            "bad_syntax",
            "no_repository_scope",
            "limit_exceeded",
            "repository_unknown",
            "loom-repo",
            "document_repo",
            "namespace.register",
        ],
    ),
    "document_link_broken": Check(
        RuleContract(
            "contract_violation",
            1,
            exceptions="External links, images, links in fenced code or in a passage the "
            "original hid, and the relative links of synced pages and ingested files are not "
            "followed.",
            uncertainty="A link to a copy of an assigned source in the same namespace that is "
            "withheld for its age reads as existing.",
        ),
        "Markdown links to a Loom document that does not exist for you: a relative path in "
        "a repository document or a Loom page, or a knowledge:<namespace>/<source_uri> "
        "link. A target you cannot read counts as missing.",
        "Point the link at the document's current address, which knowledge.list finds, or "
        "remove it.",
        ["knowledge:<namespace>/<source_uri>", "knowledge.list"],
    ),
    "derived_from_gone": Check(
        RuleContract(
            "contract_violation",
            1,
            uncertainty="The source is not named here: knowledge.get names it to readers of "
            "the source.",
        ),
        "Documents built from a source that was deleted or is no longer available (derived_from).",
        "Rebuild the document with knowledge.upsert and a derived_from list that leaves the "
        "source out or names its replacement.",
        ["derived_from", "knowledge.upsert", "knowledge.get"],
    ),
    "anchor_precision_low": Check(
        RuleContract(
            "usage_heuristic",
            1,
            exceptions="Moved marks are reported apart and never raise it, and so are marks "
            "whose code had returned to the text when they closed; a kind with fewer than 10 "
            "closes in the window is not judged.",
            uncertainty="Marks people leave open never close; they are counted apart as open "
            "for more than 30 days.",
            windowed=True,
        ),
        "Repositories where, over the last 30 days, fewer than half of the closed changed, "
        "missing and unresolved marks of one anchor channel or one change kind closed by a "
        "text or anchor change rather than a confirm.",
        "Turn the noisy kind down; each listed repository and kind names its switch.",
        [
            "code.repo.set_documents",
            "auto_anchors",
            "auto_anchor_exclude",
            "body_marks",
            "document_auto_anchors",
        ],
    ),
    "near_duplicate_sections": Check(
        RuleContract(
            "usage_heuristic",
            1,
            exceptions="Documents with check: false or loom-check: false, chunks of a passage "
            "the original hid, sections whose remaining chunks cover under 400 characters, "
            "chunks under another embedding model and sections beyond the first 20,000 are not "
            "compared.",
            uncertainty="Candidates are each section's 5 nearest sections by a fixed "
            "128-dimension random projection of its summed embeddings, then checked on the "
            "full embeddings; an embedding also holds its chunk's title and headings, so the "
            "same text under other titles can score lower, and is then found by its text.",
        ),
        "Sections of different documents whose stored embeddings are near-identical (at or "
        "above the embedder's calibrated duplicate threshold, 0.95 when uncalibrated), or "
        "whose text is the same. A section found in 5 or more documents is shared "
        "boilerplate: listed once and not counted.",
        "Keep one copy and link to it from the others, or merge the documents. Keep a "
        "document out of content checks with knowledge.update_metadata check: false or "
        "loom-check: false frontmatter.",
        ["knowledge.update_metadata", "check", "loom-check"],
    ),
    "document_over_budget": Check(
        RuleContract(
            "usage_heuristic",
            1,
            exceptions="Ingested files and synced pages are not measured.",
        ),
        "Documents written as text and repository documents larger than the document budget "
        "(document_budget_bytes, 32768 by default), in UTF-8 bytes.",
        "Split the document; or keep it out of content checks with knowledge.update_metadata "
        "check: false or loom-check: false frontmatter.",
        ["document_budget_bytes", "knowledge.update_metadata", "check", "loom-check"],
    ),
    "section_over_budget": Check(
        RuleContract(
            "usage_heuristic",
            1,
            exceptions="Ingested files and synced pages are not measured.",
        ),
        "Sections of documents written as text and of repository documents larger than the "
        "section budget (section_budget_bytes, 8192 by default), in UTF-8 bytes.",
        "Split the section under more headings; or keep the document out of content checks "
        "with knowledge.update_metadata check: false or loom-check: false frontmatter.",
        ["section_budget_bytes", "knowledge.update_metadata", "check", "loom-check"],
    ),
}

_SOURCE_GONE = {
    "deleted": "a source it was built from was deleted",
    "gone": "a source it was built from is no longer available",
}
# The rows of anchor_invalid's own read: documents, also those whose only warnings are
# ones anchor_broken reports.
_WARNED_READ = "documents with anchor warnings"
# The rows of document_link_broken's own read: its cut comes before the head-file check.
_LINKS_READ = (
    "links to no stored document, before those to repository files held at the head were left out"
)
# The rules whose population is the live documents, or that count those not checked:
# all but flag precision, which counts repositories.
_COVERED = frozenset(CHECKS) - {"anchor_precision_low"}
_CROSS_CUT = "links into other namespaces past the first {n} were not checked; the count is a floor"
_UNPAGED = (
    "no cursor goes past the last place listed: its document's address is too long for a "
    "sample cursor"
)


@dataclass
class DocumentChecks:
    """What the check found, and which of its rules ran, were skipped (their read failed)
    or do not apply to the report."""

    findings: list[DocumentFinding] = field(default_factory=list)
    rules_run: list[str] = field(default_factory=list)
    rules_skipped: dict[str, str] = field(default_factory=dict)
    inapplicable: dict[str, str] = field(default_factory=dict)
    # "code: reason" lines for knowledge.inspect's `skipped`
    skipped: list[str] = field(default_factory=list)
    # repository id -> its flag precision, when anchor_precision_low ran
    precision: dict[str, RepoPrecision] = field(default_factory=dict)


@dataclass
class _Result:
    population: int | None
    places: list[Place] = field(default_factory=list)
    cut: int = 0  # the bound a read stopped at: the count is a floor
    resume: Key | None = None  # the last key a cut read kept: the next page goes on after it
    unchecked: int = 0  # documents whose record is too old or behind their text
    cut_rows: str = "problems"  # what a cut read's rows are
    cross_cut: int = 0  # the bound the read of links into other namespaces stopped at
    links_cut: int = 0  # documents whose record kept only their first LINKS_MAX links
    repos_cut: int = 0  # the bound the read of the namespace's repositories stopped at
    # anchor_precision_low: the repositories with a low kind (the count), and those kinds
    low: list[LowPrecision] = field(default_factory=list)
    partial: bool = False  # the rule compared part of the namespace: the count is a floor
    notes: list[str] = field(default_factory=list)  # the rule's own `skipped` lines

    def count(self, places: Sequence[Place]) -> int:
        """Distinct documents among `places` (shared boilerplate is not counted), or for a
        rule with no place the repositories it found low."""
        if self.low:
            return len({x.repo for x in self.low})
        return len({p.source_uri for p in places if not p.boilerplate})


# The types of each rule's page key, which a cursor must match.
_KEY_TYPES: dict[str, tuple[type, ...]] = {
    "anchor_broken": (str, str),
    "anchor_invalid": (str, int),
    "document_link_broken": (str, int),
    "derived_from_gone": (str, str),
    "anchor_precision_low": (),
    "near_duplicate_sections": (int, str, str),
    "document_over_budget": (str, int),
    "section_over_budget": (str, int),
}


def after_key(code: str, cursor: str) -> Key:
    """The key `cursor` resumes `code`'s places after. CursorError for a cursor another
    finding, rule version or page key answered."""
    key = rules.decode_cursor(cursor, code=code, version=CHECKS[code].contract.version)
    if tuple(type(k) for k in key) != _KEY_TYPES[code] or not key:
        raise rules.CursorError("a cursor of another finding")
    return key


# Whether a report names nothing at an address: a copy of an assigned source nobody
# verified within the bound. The namespace's counts still count it.
Hides = Callable[[str], Awaitable[bool]]


class _Run:
    def __init__(
        self,
        org: str,
        namespace: str,
        source_uri: str,
        hides: Hides,
        mark_namespaces: marks_read.MarkNamespaces,
        budgets: Budgets = rules.DEFAULT_BUDGETS,
        *,
        full: bool = False,
    ) -> None:
        self.org = org
        self.namespace = namespace
        self.source_uri = source_uri
        self.hides = hides
        self.mark_namespaces = mark_namespaces
        self.budgets = budgets
        self.full = full  # the report of one finding: the near-duplicate rule's wider bound
        self.coverage = parses.ParseCoverage(
            live=0, unparsed=0, before_links=0, links_cut=0, before_bytes=0
        )
        self.precision: dict[str, RepoPrecision] = {}
        self._repo_ids: asyncio.Future[list[str]] | None = None
        self.repos_cut = 0  # set by `repo_ids` when the namespace's scope holds more
        self._over: asyncio.Future[list[parses.OverBudgetRow]] | None = None

    async def anchor_broken(self, after: Key | None) -> _Result:
        # one document's rows are read by its address, whatever their repository
        rows = await document_anchors.broken(
            self.org,
            self.namespace,
            code_namespaces=[] if self.source_uri else await self.code_namespaces(),
            after=_pair(after),
            limit=rules.ROWS_MAX + 1,
            source_uri=self.source_uri,
        )
        places = {
            (str(r["source_uri"]), str(r["anchor_key"])): Place(
                str(r["source_uri"]),
                (str(r["source_uri"]), str(r["anchor_key"])),
                _anchor_detail(r),
                section_key=str(r["section_key"]),
                section_path=tuple(r["section_path"]),
            )
            for r in rows[: rules.ROWS_MAX]
        }
        found = list(places.values())  # an anchor in several repositories is one place
        return _Result(
            self.coverage["live"], found, *_cut(len(rows), found[-1:]), repos_cut=self.repos_cut
        )

    async def anchor_invalid(self, after: Key | None) -> _Result:
        rows = await parses.warned(
            self.org,
            self.namespace,
            after_uri=str(after[0]) if after else "",
            limit=rules.ROWS_MAX + 1,
            source_uri=self.source_uri,
        )
        read = [(uri, decode_warnings(text)) for uri, text in rows[: rules.ROWS_MAX]]
        places = [
            Place(uri, (uri, i), warning_text(w), address=w.section)
            for uri, warnings in read
            for i, w in enumerate(warnings)
            if w.code in rules.INVALID_WARNINGS
        ]
        # A document may hold only warnings anchor_broken reports: resume after its last.
        last = [Place(uri, (uri, len(ws) - 1), "") for uri, ws in read[-1:]]
        return _Result(
            self.coverage["live"],
            places,
            *_cut(len(rows), last),
            unchecked=self.coverage["unparsed"],
            cut_rows=_WARNED_READ,
        )

    async def document_link_broken(self, after: Key | None) -> _Result:
        own, cross = await gather_or_cancel(
            parses.unresolved_links(
                self.org,
                self.namespace,
                links_since=rules.LINKS_SINCE_PARSE_VERSION,
                after=_link_after(after),
                limit=rules.ROWS_MAX + 1,
                source_uri=self.source_uri,
            ),
            parses.cross_links(
                self.org,
                self.namespace,
                links_since=rules.LINKS_SINCE_PARSE_VERSION,
                limit=rules.CROSS_LINKS_MAX + 1,
                source_uri=self.source_uri,
            ),
        )
        kept = own[: rules.ROWS_MAX]
        cut, resume = _cut(len(own), [_link_place(r) for r in kept[-1:]])
        broken = await self.not_at_head(kept)
        # past a cut of its own links, the next page reads the links into other namespaces too
        broken += [
            r
            for r in await _missing_for_caller(self.org, cross[: rules.CROSS_LINKS_MAX])
            if resume is None or _link_place(r).key <= resume
        ]
        return _Result(
            self.coverage["live"],
            [_link_place(r) for r in broken],
            cut,
            resume,
            unchecked=self.coverage["unparsed"] + self.coverage["before_links"],
            cut_rows=_LINKS_READ,
            cross_cut=rules.CROSS_LINKS_MAX if len(cross) > rules.CROSS_LINKS_MAX else 0,
            links_cut=self.coverage["links_cut"],
        )

    async def not_at_head(self, links: list[parses.MdLinkRow]) -> list[parses.MdLinkRow]:
        """`links` without those to a Markdown file of the repository whose trunk is the
        namespace, which its index holds at the head: the mirror writes a repository's
        documents into its trunk and may have left the file out (outside its selection,
        over its cap), and the file exists. An address naming another repository holds no
        document the mirror writes here."""
        targets = {
            r["target_uri"]: found
            for r in links
            if (found := repo_document_of(r["target_uri"], [KIND_TAG])) is not None
        }
        if not targets:
            return links
        repos = repositories_by_id(self.org)
        paths = {
            uri: path
            for uri, (rid, path) in targets.items()
            if rid in repos and repos[rid].code_namespace == self.namespace
        }
        held = await memory_links.present_paths(self.org, self.namespace, list(paths.values()))
        return [r for r in links if paths.get(r["target_uri"]) not in held]

    async def derived_from_gone(self, after: Key | None) -> _Result:
        rows = await document_links.gone_sources(
            self.org,
            self.namespace,
            after=_pair(after),
            limit=rules.ROWS_MAX + 1,
            source_uri=self.source_uri,
        )
        places = [
            Place(uri, (uri, edge), _SOURCE_GONE.get(state, _SOURCE_GONE["gone"]), address="")
            for uri, edge, state in rows[: rules.ROWS_MAX]
        ]
        return _Result(self.coverage["live"], places, *_cut(len(rows), places[-1:]))

    async def anchor_precision_low(self, _after: Key | None) -> _Result:
        repos = repositories_by_id(self.org)
        known = [repos[rid] for rid in await self.repo_ids() if rid in repos]
        reads = await CodeReaders(self.org).reads_many([r.code_namespace for r in known])
        readable = [r for r in known if reads[r.code_namespace]]
        folds = await gather_or_cancel(
            *(_fold(self.org, r, self.mark_namespaces) for r in readable)
        )
        low: list[LowPrecision] = []
        judged = 0
        for repo, fold in zip(readable, folds, strict=True):
            self.precision[repo.repo_id] = _served(fold)
            low += [_low(repo.repo_id, b) for b in rules.low_buckets(fold)]
            judged += any(
                b.judged() >= rules.PRECISION_MIN_CLOSED
                for b in fold.buckets.values()
                if b.dimension in ("channel", "change_kind")
            )
        return _Result(judged, low=low, repos_cut=self.repos_cut)

    async def near_duplicate_sections(self, _after: Key | None) -> _Result:
        found = await near_duplicates.find(
            self.org, self.namespace, source_uri=self.source_uri, full=self.full
        )
        places: list[Place] = []
        for group in found.groups:
            places += await self._group_places(group, found.addresses)
        return _Result(self.coverage["live"], places, partial=found.partial, notes=found.notes)

    async def _group_places(self, group: Group, addresses: dict[Node, str]) -> list[Place]:
        """The places of one group (in a report of one document, of that document's
        sections): shared boilerplate's first BOILERPLATE_LISTED, else each with the
        section of another document it is closest to."""
        own = [n for n in group.nodes if not self.source_uri or n[0] == self.source_uri]
        if group.boilerplate:
            detail = (
                f"shared boilerplate: this section's text is in {group.documents} documents "
                "(listed once, not counted)"
            )
            return [_group_place(group, n, addresses, detail) for n in own[:BOILERPLATE_LISTED]]
        best = partners(group)
        return [
            _group_place(group, n, addresses, await self._partner(best.get(n, []), addresses))
            for n in own
        ]

    async def _partner(
        self, found: list[tuple[Node, float | None]], addresses: dict[Node, str]
    ) -> str:
        """The detail of one section of a group: the first of `found`, the sections it pairs
        with, best first, that the bound does not withhold."""
        for other, cosine in found:
            if await self.hides(other[0]):
                continue
            where = addresses.get(other, "")
            named = f"`{other[0]}` › {where}" if where else f"`{other[0]}`"
            if cosine is None:
                return f"the same text as {named}"
            return f"near-identical to {named} (cosine {cosine:.2f})"
        return "near-identical to a section of a document not named here"

    async def over_budget_rows(self, after: Key | None) -> list[parses.OverBudgetRow]:
        """The documents over a budget, from the cursor's document on: one read, which
        both budget rules share (a run has one cursor). A row may be one the budgets do
        not measure (`_measured`)."""
        if self._over is None:
            self._over = asyncio.ensure_future(
                parses.over_budget(
                    self.org,
                    self.namespace,
                    bytes_since=rules.BYTES_SINCE_PARSE_VERSION,
                    document_bytes=self.budgets.document_bytes,
                    section_bytes=self.budgets.section_bytes,
                    after_uri=str(after[0]) if after else "",
                    limit=rules.ROWS_MAX + 1,
                    source_uri=self.source_uri,
                )
            )
        return await self._over

    async def document_over_budget(self, after: Key | None) -> _Result:
        rows = await self.over_budget_rows(after)
        kept = rows[: rules.ROWS_MAX]
        limit = self.budgets.document_bytes
        places = [
            Place(
                r["source_uri"],
                (r["source_uri"], 0),
                f"{r['content_bytes']} bytes; the budget is {limit}",
                address="",
            )
            for r in kept
            if r["content_bytes"] > limit and _measured(r)
        ]
        last = [Place(r["source_uri"], (r["source_uri"], 0), "") for r in kept[-1:]]
        return _Result(
            self.coverage["live"],
            places,
            *_cut(len(rows), last),
            unchecked=self.coverage["unparsed"] + self.coverage["before_bytes"],
        )

    async def section_over_budget(self, after: Key | None) -> _Result:
        rows = await self.over_budget_rows(after)
        kept = rows[: rules.ROWS_MAX]
        limit = self.budgets.section_bytes
        places = [
            Place(
                r["source_uri"],
                (r["source_uri"], i + 1),
                f"{n} bytes; the budget is {limit}",
                section_key=key,
                section_path=tuple(path),
            )
            for r in kept
            if _measured(r)
            for key, path, n, i in zip(
                r["big_keys"], r["big_paths"], r["big_bytes"], r["big_index"], strict=True
            )
        ]
        # a cut read goes on after the last document it kept, whole
        last = [Place(r["source_uri"], (r["source_uri"], rules.KEY_INT_MAX), "") for r in kept[-1:]]
        return _Result(
            self.coverage["live"],
            places,
            *_cut(len(rows), last),
            unchecked=self.coverage["unparsed"] + self.coverage["before_bytes"],
        )

    async def repo_ids(self) -> list[str]:
        """The first `_REPOS_MAX` by id of the repositories the namespace's records are
        scoped to, setting `repos_cut` when there are more: one read, which anchor_broken
        and anchor_precision_low share."""
        if self._repo_ids is None:
            self._repo_ids = asyncio.ensure_future(
                parses.repos_of_namespaces(self.org, [self.namespace], limit=_REPOS_MAX + 1)
            )
        ids = await self._repo_ids
        self.repos_cut = _REPOS_MAX if len(ids) > _REPOS_MAX else 0
        return ids[:_REPOS_MAX]

    async def code_namespaces(self) -> list[str]:
        """The code namespaces of the configured repositories the namespace's records are
        scoped to, and '' for the anchors that found none."""
        names = {rid: r.code_namespace for rid, r in repositories_by_id(self.org).items()}
        return [names[rid] for rid in await self.repo_ids() if rid in names] + [""]


_RULES: dict[str, Callable[[_Run, Key | None], Awaitable[_Result]]] = {
    "anchor_broken": _Run.anchor_broken,
    "anchor_invalid": _Run.anchor_invalid,
    "document_link_broken": _Run.document_link_broken,
    "derived_from_gone": _Run.derived_from_gone,
    "anchor_precision_low": _Run.anchor_precision_low,
    "near_duplicate_sections": _Run.near_duplicate_sections,
    "document_over_budget": _Run.document_over_budget,
    "section_over_budget": _Run.section_over_budget,
}


def _group_place(group: Group, node: Node, addresses: dict[Node, str], detail: str) -> Place:
    uri, key = node
    return Place(
        uri,
        (group.number, uri, key),
        detail,
        address=addresses.get(node, ""),
        group=group.number,
        boilerplate=group.boilerplate,
    )


def _measured(row: parses.OverBudgetRow) -> bool:
    """Whether the budgets measure the document: one written as text in Loom or a
    repository's (`check_rules.OWNERS_MEASURED`), never an ingested file or a synced page."""
    owner = text_owner(
        source_uri=row["source_uri"],
        tags=row["tags"],
        metadata=json_object(row["metadata"]),
        actor=row["actor"],
        fmt=row["format"],
        ingestion_id=row["ingestion_id"],
        source_link="",
        repo_names={},
    )
    return owner.kind in rules.OWNERS_MEASURED


def _cut(read: int, last: Sequence[Place]) -> tuple[int, Key | None]:
    """A read of more than ROWS_MAX rows keeps ROWS_MAX: the count is a floor, and the next
    page goes on after the `last` place it kept."""
    if read <= rules.ROWS_MAX:
        return 0, None
    return rules.ROWS_MAX, last[-1].key if last else None


def _link_place(r: parses.MdLinkRow) -> Place:
    return Place(
        r["source_uri"],
        (r["source_uri"], r["ordinal"]),
        f"link to `{r['raw']}`: no Loom document there",
        section_key=r["section_key"],
        line=r["line"],
    )


def _pair(after: Key | None) -> tuple[str, str] | None:
    return (str(after[0]), str(after[1])) if after else None


def _link_after(after: Key | None) -> tuple[str, int] | None:
    return (str(after[0]), int(after[1])) if after else None


def _anchor_detail(row: dict[str, object]) -> str:
    """The declaration as written, its channel, kind and state: never where the code was,
    at which commit, or who changed it."""
    if row["state"] == "missing":
        state = "missing — nothing at the indexed head"
    elif row["reason"] != "ambiguous":
        state = "unresolved — no definition by that name"
    elif row["repo_id"]:
        state = "unresolved — several definitions by that name"
    else:  # a match in several repositories places the row in none of them
        state = "unresolved — held by several repositories in scope"
    return f"`{row['declared']}` ({row['channel']} {row['kind']}): {state}"


async def _missing_for_caller(org: str, links: list[parses.MdLinkRow]) -> list[parses.MdLinkRow]:
    """The links into other namespaces whose target the caller cannot know of (an
    unreadable namespace, a withheld copy) or that holds no live document: alike."""
    live = await _live_for_caller(org, {(r["target_namespace"], r["target_uri"]) for r in links})
    return [r for r in links if (r["target_namespace"], r["target_uri"]) not in live]


async def _live(org: str, targets: Collection[Address]) -> set[Address]:
    """The targets that hold a live document; no permission is checked."""
    if not targets:
        return set()
    heads = await link_targets.heads(org, targets)
    return {t for t, head in heads.items() if not head.deleted}


async def _live_for_caller(org: str, targets: Collection[Address]) -> set[Address]:
    """The targets that hold a live document the caller may know of: one in a namespace
    the caller cannot read, or a withheld copy, reads as missing."""
    if not targets:
        return set()
    return await _live(org, await link_targets.readable(org, targets))


async def _fold(
    org: str, repo: Repository, namespaces: marks_read.MarkNamespaces
) -> rules.PrecisionFold:
    """The repository's closed parts in the window, in the namespaces the caller reads that
    hold an open mark in it or saw one open or close in the window."""
    now = utc_now()
    since = now - timedelta(days=rules.PRECISION_WINDOW_DAYS)
    holding, active = await namespaces.of(repo.repo_id, first=since.date(), last=now.date())
    rows, open_old = await document_marks.precision_counts(
        org, repo.repo_id, sorted({*holding, *active}), since=since
    )
    counts = [
        rules.PartCount(
            channel=str(r["channel"]),
            state=str(r["state"]),
            change_kind=str(r["change_kind"]),
            def_kind=str(r["def_kind"]),
            how=str(r["how"]),
            closer=str(r["closer"]),
            format_only=int(r["format_only"]),
            closed=int(r["closed"]),
        )
        for r in rows
    ]
    return rules.precision(counts, open_old=open_old)


def _served(fold: rules.PrecisionFold) -> RepoPrecision:
    order = ("channel", "change_kind", "state", "def_kind", "closer")
    buckets = sorted(fold.buckets.values(), key=lambda b: (order.index(b.dimension), b.value))
    return RepoPrecision(
        window_days=rules.PRECISION_WINDOW_DAYS,
        buckets=[
            PrecisionBucket(
                dimension=b.dimension,
                value=b.value,
                by_text=b.by_text,
                by_confirm=b.by_confirm,
                format_only=b.format_only,
                returned=b.returned,
                other=b.other,
                precision=b.precision(),
            )
            for b in buckets
        ],
        confirms=ConfirmShares(
            confirms=fold.confirms,
            by_person=fold.by_person,
            by_agent=fold.by_agent,
            agent_share=fold.by_agent / fold.confirms if fold.confirms else None,
        ),
        open_over_window=fold.open_old,
    )


def _low(repo_id: str, b: rules.Bucket) -> LowPrecision:
    assert b.dimension in ("channel", "change_kind")
    return LowPrecision(
        repo=repo_id,
        dimension=b.dimension,
        value=b.value,
        precision=b.precision() or 0.0,
        closed=b.judged(),
        remedy=rules.remedy_for(b.dimension, b.value),
    )


async def run_checks(
    org: str,
    namespace: str,
    *,
    codes: Collection[str],
    sample_limit: int,
    hides: Hides,
    mark_namespaces: marks_read.MarkNamespaces,
    source_uri: str = "",
    after: Key | None = None,
    budgets: Budgets = rules.DEFAULT_BUDGETS,
    full: bool = False,
) -> DocumentChecks:
    """Run `codes` (in `check_rules.CODES` order) over the namespace's live documents, or
    over the one at `source_uri`. `after` (from one code's `after_key`) resumes that one
    code's places. `hides` and `mark_namespaces` are the caller's, so a request reads the
    withheld copies and each repository's mark namespaces once. `budgets` are the size
    budgets; `full` (the report of one finding) widens the near-duplicate rule's bound.
    Reads only; a rule whose read fails is skipped by name."""
    run = _Run(org, namespace, source_uri, hides, mark_namespaces, budgets, full=full)
    out = DocumentChecks()
    wanted = [c for c in rules.CODES if c in codes]
    if source_uri and "anchor_precision_low" in wanted:
        wanted.remove("anchor_precision_low")
        out.inapplicable["anchor_precision_low"] = _ONE_DOCUMENT
        out.skipped.append(f"anchor_precision_low: {_ONE_DOCUMENT}")
    if source_uri and await run.hides(source_uri):
        # a copy the bound withholds answers as an address that holds nothing
        results: list[_Result | None] = [_Result(0) for _ in wanted]
    else:
        if not _COVERED.isdisjoint(wanted):
            run.coverage = await parses.parse_coverage(
                org,
                namespace,
                links_since=rules.LINKS_SINCE_PARSE_VERSION,
                bytes_since=rules.BYTES_SINCE_PARSE_VERSION,
                source_uri=source_uri,
            )
        results = await gather_or_cancel(*(_guarded(c, _RULES[c](run, after), out) for c in wanted))
    pages: dict[str, _Page] = {}
    for code, result in zip(wanted, results, strict=True):
        if result is not None:
            pages[code] = await _page(run, code, result, sample_limit=sample_limit, after=after)
            _note(code, pages[code], out)
    listed_all = [p for page in pages.values() for p in page.listed]
    sections = await _addresses(org, namespace, listed_all)
    for code, page in pages.items():
        out.findings.append(_finding(code, page, sections, sample_limit))
        out.rules_run.append(code)
    out.precision = run.precision
    return out


@dataclass(frozen=True)
class _Page:
    result: _Result
    ahead: list[Place]  # the places after the cursor: what the finding counts
    listed: list[Place]
    cursor: str | None  # resumes after the last place listed
    unpaged: bool  # more remain, and the last place's key is too long for a cursor


async def _page(
    run: _Run, code: str, result: _Result, *, sample_limit: int, after: Key | None
) -> _Page:
    """The places of one rule a report counts and lists. A read may hold a few at or
    before the cursor (a document's warnings, the links into other namespaces): only those
    after it count. Those of a copy the bound withholds are counted and never named. A
    page of near duplicates never splits a group. A report that asks for no samples serves
    no cursor: the next page starts where it did."""
    ahead = [p for p in result.places if after is None or p.key > after]
    named = [p for p in ahead if not await run.hides(p.source_uri)] if sample_limit else []
    whole_groups = code == "near_duplicate_sections"
    listed, next_key = rules.page(named, limit=sample_limit, whole_groups=whole_groups)
    if sample_limit and next_key is None and len(listed) == len(named):
        next_key = result.resume
    version = CHECKS[code].contract.version
    cursor = None if next_key is None else rules.encode_cursor(code, version, next_key)
    return _Page(result, ahead, listed, cursor, unpaged=next_key is not None and cursor is None)


async def _guarded(code: str, read: Awaitable[_Result], out: DocumentChecks) -> _Result | None:
    """One rule's read; a failure skips the rule by name. A store that is down or
    overloaded fails the call."""
    try:
        return await read
    except BACKEND_NOT_NOW:
        raise
    except near_duplicates.Skipped as exc:
        # a bound the rule names, not a failure: the reason says how to run it
        out.rules_skipped[code] = str(exc)
        out.skipped.append(f"{code}: {exc}")
        return None
    except Exception as exc:  # noqa: BLE001 — a read-only report; one rule must not sink the rest
        degradations.partial("knowledge", "document_check_skipped", f"{code}: {type(exc).__name__}")
        log.warning("knowledge.inspect %s skipped: %s", code, exc)
        out.rules_skipped[code] = type(exc).__name__
        out.skipped.append(f"{code}: {type(exc).__name__}")
        return None


def _note(code: str, page: _Page, out: DocumentChecks) -> None:
    """The `skipped` lines of a rule that ran: what the rule says of its own bounds,
    documents it did not check, a read cut, a page no cursor goes past."""
    result = page.result
    out.skipped += [f"{code}: {n}" for n in result.notes]
    if result.unchecked:
        out.skipped.append(f"{code}: {_not_checked(result.unchecked)}")
    if result.cut:
        out.skipped.append(
            f"{code}: more than {result.cut} {result.cut_rows}; the count is a floor"
        )
    if result.cross_cut:
        out.skipped.append(f"{code}: {_CROSS_CUT.format(n=result.cross_cut)}")
    if result.repos_cut:
        n = result.repos_cut
        out.skipped.append(
            f"{code}: the documents are scoped to more than {n} repositories: those past the "
            f"first {n} by id were not checked; the count is a floor"
        )
    if result.links_cut:
        out.skipped.append(f"{code}: {_links_cut(result.links_cut)}")
    if page.unpaged:
        out.skipped.append(f"{code}: {_UNPAGED}")


def _links_cut(n: int) -> str:
    """The line of `n` documents whose links past the LINKS_MAX-th were not checked."""
    holds = "1 document holds" if n == 1 else f"{n} documents hold"
    return (
        f"{holds} more than {LINKS_MAX} links: those past the {LINKS_MAX}th were not checked; "
        "the count is a floor"
    )


def _not_checked(n: int) -> str:
    """The line of `n` documents whose parse record is too old or behind their text, in
    words that agree with `n`, with the anchor worker's state when its reconcile leg is off."""
    documents, its, them = (
        ("1 document was", "its", "it") if n == 1 else (f"{n} documents were", "their", "them")
    )
    line = (
        f"{documents} not checked: {its} parse record is older than this release or behind "
        f"{its} text"
    )
    if settings.code_doc_anchors_enabled:
        return line
    return f"{line}; the anchor worker's reconcile leg parses {them} and is off on this server"


async def _addresses(
    org: str, namespace: str, places: Sequence[Place]
) -> dict[tuple[str, Key], str]:
    """(source_uri, key) -> the address of each listed place: one read of the sections of
    the documents whose places name a section by key."""
    keyed = sorted(
        {p.source_uri for p in places if p.address is None and p.section_key != DOCUMENT_KEY}
    )
    found = await parses.sections_of_many(org, [(namespace, uri) for uri in keyed]) if keyed else {}
    lookups = {uri: SectionLookup(from_record(cols)) for (_, uri), cols in found.items()}
    out: dict[tuple[str, Key], str] = {}
    for p in places:
        if p.address is not None:
            out[(p.source_uri, p.key)] = p.address
        elif p.section_key == DOCUMENT_KEY:
            out[(p.source_uri, p.key)] = ""
        else:
            lookup = lookups.get(p.source_uri)
            named = lookup.address(p.section_key) if lookup is not None else ""
            out[(p.source_uri, p.key)] = named or SEPARATOR.join(p.section_path)
    return out


def _finding(
    code: str, page: _Page, sections: dict[tuple[str, Key], str], sample_limit: int
) -> DocumentFinding:
    check = CHECKS[code]
    contract = check.contract
    result = page.result
    count = result.count(page.ahead)
    pop = result.population
    places = [
        FindingSection(
            source_uri=p.source_uri,
            section=sections[(p.source_uri, p.key)],
            detail=p.detail,
            line=p.line,
            group=p.group,
            boilerplate=p.boilerplate,
        )
        for p in page.listed
    ]
    # a place withheld or past the page leaves `listed` short of `ahead`
    partial = (
        result.cut
        or result.cross_cut
        or result.links_cut
        or result.repos_cut
        or result.unchecked
        or result.partial
    )
    whole = not partial and len(page.listed) == len(page.ahead)
    return DocumentFinding(
        code=code,
        kind=contract.kind,
        rule_version=contract.version,
        source_op=SOURCE_OP,
        window_seconds=rules.PRECISION_WINDOW_DAYS * 86_400 if contract.windowed else None,
        severity="warning" if count else "info",
        count=count,
        population=pop,
        share=min(count / pop, 1.0) if pop else 0.0,
        sample_limit=sample_limit,
        samples=list(dict.fromkeys(p.source_uri for p in page.listed)),
        samples_complete=whole,
        sections=places,
        next_sample_cursor=page.cursor,
        repositories=result.low,
        detail=check.detail,
        remedy=check.remedy,
        refs=check.refs,
        exceptions=contract.exceptions,
        uncertainty=contract.uncertainty,
    )


def meaning(code: str) -> str:
    """The rule's `detail`, for namespace.findings_history; '' for a code this build lacks."""
    check = CHECKS.get(code)
    return check.detail if check is not None else ""


# not a setting: the dry runs of one call that read the code index at once
_DRY_RUNS_AT_ONCE = 8


@dataclass(frozen=True)
class TextChecks:
    """What `check_texts` answers: one result per text, in the order sent, and the
    "code: reason" lines for knowledge.inspect's `skipped`."""

    results: list[CheckTextResult]
    skipped: list[str]


async def check_texts(org: str, texts: Sequence[CheckTextIn]) -> TextChecks:
    """Parse each text as the repository mirror would and answer its anchors, its anchor
    warnings and its broken links, in the order sent, storing nothing. A repository the
    caller cannot read answers as an unknown one, field for field. As in the stored check,
    a call reads its first CROSS_LINKS_MAX targets in other namespaces and a text its
    first LINKS_MAX links: no link past either is broken, and `skipped` names the cut."""
    groups: dict[str, list[CheckTextIn]] = {}
    for entry in texts:
        groups.setdefault(entry.repo, []).append(entry)
    repos = await gather_or_cancel(*(readable_repo(org, ref) for ref in groups))
    parsed = {
        ref: await _parsed(org, repo, groups[ref])
        for ref, repo in zip(groups, repos, strict=True)
        if repo is not None
    }
    cross = sorted({target for group in parsed.values() for target in group.cross})
    past = cross[rules.CROSS_LINKS_MAX :]
    held = await _live_for_caller(org, cross[: rules.CROSS_LINKS_MAX]) | set(past)
    answers: dict[str, Iterator[CheckTextResult]] = {
        ref: iter(_results(parsed[ref], held) if ref in parsed else [_unknown(e) for e in entries])
        for ref, entries in groups.items()
    }
    skipped = []
    if past:
        skipped.append(f"document_link_broken: {_CROSS_CUT.format(n=rules.CROSS_LINKS_MAX)}")
    if cut := sum(d.links.cut for group in parsed.values() for d in group.dries):
        skipped.append(f"document_link_broken: {_links_cut(cut)}")
    return TextChecks([next(answers[entry.repo]) for entry in texts], skipped)


def _unknown(entry: CheckTextIn) -> CheckTextResult:
    warning = AnchorWarning("repository_unknown")
    return CheckTextResult(
        repo=entry.repo,
        repo_path=entry.repo_path,
        known=False,
        warnings=[_warning_out(warning)],
    )


@dataclass(frozen=True)
class _Group:
    """One repository's texts, parsed, and what each is checked against."""

    repository: Repository
    entries: Sequence[CheckTextIn]
    dries: list[DryRun]  # one per entry
    head: str  # the indexed commit; '' before the first index
    selects: Callable[[str], bool]  # whether the mirror stores the file at a path
    # the link targets in the trunk code namespace a live document, or a Markdown file the
    # index holds at the head, is at (the mirror may have left the file out)
    found: set[Address]
    cross: set[Address]  # the link targets in other namespaces, read once for the call


async def _parsed(org: str, repository: Repository, entries: Sequence[CheckTextIn]) -> _Group:
    rid, cns = repository.repo_id, repository.code_namespace
    uris = [repo_address(rid, e.repo_path) for e in entries]
    # not served: the rows the mirror's writes would replace (a tombstone too), read beside
    # the records; the dry runs plan over them and answer only the sent texts
    stored, wave = await asyncio.gather(
        get_many_by_uris(org, cns, uris, include_superseded=True),
        WaveReads.read((org, cns, uri) for uri in uris),
    )
    heads = {d.source_uri: d for d in stored}
    rows = [
        _document_row(org, repository, uri, e.content, heads.get(uri))
        for uri, e in zip(uris, entries, strict=True)
    ]
    # read before the dry runs, which share it: their scope is the repository
    target = (await wave.targets(org, [rid])).get(rid)
    reads = CodeReaders(org).reads
    dries = await bounded_gather(
        _DRY_RUNS_AT_ONCE,
        (dry_run(r, prior=heads.get(r.source_uri), writer_reads=reads, wave=wave) for r in rows),
    )
    options = target.options if target is not None else None
    links = [link for d in dries for link in d.links.found]
    # split as the stored rule splits them: a link naming no namespace is the trunk's
    trunk = ("", cns)
    own = {(cns, uri) for link in links if link.target_namespace in trunk for uri in _uris(link)}
    cross = {
        (link.target_namespace, link.target_uri)
        for link in links
        if link.target_namespace not in trunk
    }
    live, at_head = await gather_or_cancel(_live(org, own), _at_head(org, repository, own))
    return _Group(
        repository,
        entries,
        dries,
        target.head if target is not None else "",
        selector(options.paths) if options is not None and options.enabled else _none,
        live | at_head,
        cross,
    )


def _results(group: _Group, cross_held: set[Address]) -> list[CheckTextResult]:
    """Each text's result; `cross_held` are the targets in other namespaces no link to
    is broken: a live document the caller may know of is there, or they were not read."""
    held = group.found | cross_held
    return [_result(e, d, group, held) for e, d in zip(group.entries, group.dries, strict=True)]


def _none(_path: str) -> bool:
    return False


def _document_row(
    org: str, repository: Repository, source_uri: str, content: str, head: DocumentRow | None
) -> DocumentRow:
    """The document the repository mirror would write of `content` at `source_uri` in the
    trunk code namespace over `head`, the row there (None for none): tagged as the
    repository's, with the sticky columns of `head`."""
    row = {
        "org": org,
        "namespace": repository.code_namespace,
        "source_uri": source_uri,
        "doc_id": "",
        "content": content,
        "tags": [KIND_TAG, f"repo:{repository.repo_id}"],
        "version": 0,
        "ingested_at": utc_now(),
    }
    return DocumentRow(**carry_sticky(head, row))


def _uris(link: DocLink) -> list[str]:
    return [uri for uri in (link.target_uri, link.alt_uri) if uri]


def _address(link: DocLink, repository: Repository, uri: str) -> Address:
    """Where `uri`, a target of `link` in a text of the repository's trunk, is."""
    return (link.target_namespace or repository.code_namespace, uri)


async def _at_head(org: str, repository: Repository, targets: Collection[Address]) -> set[Address]:
    """The targets that are documents of the repository whose Markdown file its index
    holds at the head."""
    paths: dict[str, Address] = {}
    for target in targets:
        found = repo_document_of(target[1], [KIND_TAG])
        if found is not None and found[0] == repository.repo_id:
            paths[found[1]] = target
    if not paths:
        return set()
    held = await memory_links.present_paths(org, repository.code_namespace, list(paths))
    return {paths[p] for p in held}


def _result(entry: CheckTextIn, dry: DryRun, group: _Group, held: set[Address]) -> CheckTextResult:
    where = SectionLookup(dry.parsed.sections)
    return CheckTextResult(
        repo=entry.repo,
        repo_path=entry.repo_path,
        known=True,
        selected=group.selects(entry.repo_path),
        indexed_commit=group.head,
        anchors=_text_anchors(dry, where),
        warnings=[_warning_out(w) for w in dry.warnings if w.code in rules.INVALID_WARNINGS],
        links_broken=[
            _link_out(link, where)
            for link in dry.links.found
            if not any(_address(link, group.repository, u) in held for u in _uris(link))
        ],
    )


def _text_anchors(dry: DryRun, where: SectionLookup) -> list[CheckTextAnchor]:
    """The text's anchors as `outline` would serve the document's: automatic anchors seen
    on outside the sections a marker turns them off in."""
    declared = {d.anchor_key: d for d in dry.parsed.explicit}
    on, off = automatic_allowed(dry.parsed), dry.parsed.auto_off_sections
    out = []
    for row in visible_in_text_order(dry.anchors, where, dry.readable):
        d = declared.get(row["anchor_key"])
        reader = row["code_namespace"] in dry.readable
        auto_seen = on and row["section_key"] not in off
        out.append(
            CheckTextAnchor(
                section=where.address(row["section_key"]),
                anchor=anchor_out(row, where, reader=reader, auto_seen=auto_seen),
                glob_re2=d.glob.re2 if d is not None and d.glob is not None else "",
                declared_path=d.path if d is not None and d.kind != "glob" else "",
                finding="anchor_broken" if rules.broken(row) else "",
            )
        )
    return out


def _warning_out(w: AnchorWarning) -> CheckTextWarning:
    return CheckTextWarning(
        code=w.code, declared=w.declared, channel=w.channel, section=w.section, text=warning_text(w)
    )


def _link_out(link: DocLink, where: SectionLookup) -> CheckTextLink:
    found = repo_document_of(link.target_uri, [KIND_TAG]) if not link.target_namespace else None
    return CheckTextLink(
        section=where.address(link.section_key),
        line=link.line,
        link=link.raw,
        target_path=found[1] if found is not None else "",
    )
