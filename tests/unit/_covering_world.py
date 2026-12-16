"""A repository, its documents' anchors and the reads `knowledge.covering` makes, held in
memory: every store and app read of `server.knowledge.app.covering` answers from here and
records what it was asked."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, cast

import pytest

from server.code.app.memory_links import IndexedFile
from server.code.app.repo_scope import Repository
from server.code.domain.anchor import Definition, names_symbol, path_matches
from server.knowledge.app import covering, marks_read
from server.knowledge.app.marks_read import (
    DocumentMarks,
    PageMarks,
    SectionIndex,
    ServedDocumentMarks,
)
from server.knowledge.domain.anchor_check import CheckState
from server.knowledge.domain.mark_notes import CheckView, ServedMark
from server.knowledge.domain.section_split import hashed_sections, text_sha256
from server.knowledge.domain.sections import SectionCol
from server.knowledge.store.documents import PageDocument, SectionSlice
from server.knowledge.store.pg_documents import Serving

ORG = "acme"
RID = "0123456789"
TRUNK = "code-widgets"
SESSION = "team"
WIDGETS = Repository(repo_id=RID, name="acme/widgets", code_namespace=TRUNK)


def anchor_row(uri: str, **over: Any) -> dict[str, Any]:
    """A live symbol anchor of `uri`'s section `Billing` on `Invoice.total`."""
    row: dict[str, Any] = {
        "namespace": SESSION,
        "source_uri": uri,
        "section_key": "k1",
        "section_path": ["Billing"],
        "section_sha256": "b" * 64,
        "anchor_key": "a1",
        "channel": "frontmatter",
        "kind": "symbol",
        "declared": "#Invoice.total",
        "path": "src/billing/invoice.py",
        "qualified_name": "billing.invoice.Invoice.total",
        "start_line": 10,
        "end_line": 20,
        "state": "fresh",
        "glob_class": "",
        "glob_rank": 0,
        "tracks": 1,
        "cited_names": [],
    }
    return row | over


def page_document(uri: str, *, namespace: str = SESSION, **over: Any) -> PageDocument:
    doc = PageDocument(
        namespace=namespace,
        source_uri=uri,
        title=uri.rsplit("/", 1)[-1],
        source_link="",
        source_modified_at="",
        actor="human:dana",
        metadata="{}",
        version=1,
        content_sha256="c" * 64,
        tags=[],
        format="",
        source_class="asserted",
        protected_by="",
    )
    return cast(PageDocument, doc | over)


def indexed(text: str, keys: dict[tuple[str, ...], str]) -> tuple[SectionIndex, dict[str, str]]:
    """The current parse record of `text` (content hash `c`*64), each section keyed by its
    path in `keys` (else `k<n>`), and each key's text hash."""
    cols = [
        SectionCol(
            keys.get(h.path, f"k{i}"),
            list(h.path),
            h.ordinal,
            h.depth,
            h.start,
            h.end,
            h.body_sha256,
            h.anchor_id,
            h.subtree_sha256,
            h.token_sha256,
        )
        for i, h in enumerate(hashed_sections(text))
    ]
    index = SectionIndex.of(
        {
            "content_sha256": "c" * 64,
            "doc_version": 1,
            "repo_ids": [RID],
            "scope_via": "frontmatter",
            "scope_ref": "",
            "sections": cols,
        }
    )
    hashes = {c.key: text_sha256(h) for c, h in zip(cols, hashed_sections(text), strict=True)}
    return index, hashes


@dataclass
class World:
    repo: Repository | None = WIDGETS
    taken: list[str] = field(default_factory=list)
    take_up_error: Exception | None = None
    anchors: list[dict[str, Any]] = field(default_factory=list)
    documents: list[PageDocument] = field(default_factory=list)
    marks: dict[tuple[str, str], tuple[ServedMark, ...]] = field(default_factory=dict)
    deleted: set[tuple[str, str]] = field(default_factory=set)
    postgres: bool = False
    definitions: list[Definition] = field(default_factory=list)  # the index's, any order
    definitions_cut: bool = False  # a read held more rows than these collapse to
    unreadable: set[str] = field(default_factory=set)
    # the documents' parse records, texts, hidden spans and the passages a person shows,
    # the indexed files, the check views a document's marks name, whether the caller
    # administers the trunk and whether the repository's Markdown files are documents
    indexes: dict[tuple[str, str], SectionIndex] = field(default_factory=dict)
    texts: dict[tuple[str, str], str] = field(default_factory=dict)
    hidden_json: dict[tuple[str, str], str] = field(default_factory=dict)  # by document
    hidden_visible: dict[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)
    files: dict[str, IndexedFile] = field(default_factory=dict)
    checks: dict[str, CheckView] = field(default_factory=dict)
    admin: bool = False
    documents_off: bool = False
    calls: list[tuple[str, Any]] = field(default_factory=list)

    def asked(self, name: str) -> list[Any]:
        return [args for called, args in self.calls if called == name]


def install(monkeypatch: pytest.MonkeyPatch, world: World) -> World:
    """Every read `covering` makes answers from `world`."""

    async def readable_repo(org: str, ref: str) -> Repository | None:
        world.calls.append(("repo", ref))
        return world.repo

    async def taken_up(org: str, home: str) -> list[str]:
        world.calls.append(("take_up", home))
        if world.take_up_error is not None:
            raise world.take_up_error
        return list(world.taken)

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        world.calls.append(("readable", list(names)))
        refused = [n for n in names if n in world.unreadable]
        if refused:
            from server.core.errors import AuthInsufficientError

            raise AuthInsufficientError(f"cannot read {refused[0]}")
        return [namespace, *names]

    async def candidates(org: str, cns: str, **kw: Any) -> list[dict[str, Any]]:
        world.calls.append(("candidates", kw))
        scope = set(kw["scope"])
        rows = [r for r in world.anchors if r["namespace"] in scope]
        return rows[: kw["limit"]]

    async def page_rows(org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        world.calls.append(("page_rows", sorted(keys)))
        return [d for d in world.documents if (d["namespace"], d["source_uri"]) in set(keys)]

    async def marks_for(org: str, docs: list[tuple[str, str]]) -> PageMarks:
        world.calls.append(("marks_for", sorted(docs)))
        return PageMarks(
            org, {k: DocumentMarks(k, None, (), ()) for k in docs}, {}, {}, {RID: TRUNK}
        )

    def served(page: PageMarks) -> dict[tuple[str, str], ServedDocumentMarks]:
        """Every document of the page, as `marks_read.served` answers it."""
        return {
            k: ServedDocumentMarks(
                k, world.indexes.get(k), world.marks.get(k, ()), (), dict(world.checks)
            )
            for k in page.docs
        }

    async def check_states(org: str, repo_ids: list[str]) -> dict[str, CheckState]:
        return {
            rid: CheckState(
                repo_id=rid,
                code_namespace=TRUNK,
                state="checked",
                checked_commit="f" * 40,
                indexed_head="f" * 40,
                documents_off=world.documents_off,
            )
            for rid in repo_ids
        }

    async def serving(org: str, docs: list[tuple[str, str]]) -> dict[tuple[str, str], Serving]:
        world.calls.append(("serving", sorted(docs)))
        return {k: Serving(True, 2, None, None) for k in docs if k in world.deleted}

    async def definitions(
        org: str, ns: str, mention: str, *, file: str, limit: int
    ) -> tuple[list[Definition], bool]:
        """The statement's answer: the definitions `mention` names, of `file` unless it is
        '', in path order, cut to `limit`."""
        world.calls.append(("definitions", {"mention": mention, "file": file, "limit": limit}))
        named = sorted(
            (
                d
                for d in world.definitions
                if names_symbol(mention, d.qualified_name, d.path)
                and (not file or path_matches(d.path, file))
            ),
            key=lambda d: (d.path, d.qualified_name),
        )
        return named[:limit], world.definitions_cut or len(named) > limit

    async def file_definitions(org: str, ns: str, path: str, **kw: Any) -> list[Definition]:
        world.calls.append(("file_definitions", (path, kw)))
        return [d for d in world.definitions if d.path == path]

    async def section_slice(
        org: str, ns: str, uri: str, start: int, end: int
    ) -> SectionSlice | None:
        world.calls.append(("section_slice", (ns, uri, start, end)))
        text = world.texts.get((ns, uri))
        hidden = world.hidden_json.get((ns, uri), "")
        shown = world.hidden_visible.get((ns, uri), ())
        return None if text is None else SectionSlice(text[start:end], hidden, shown)

    async def indexed_files(org: str, ns: str, paths: list[str]) -> dict[str, IndexedFile]:
        return {p: world.files[p] for p in paths if p in world.files}

    async def row_reach(org: str, ns: str, role: Any) -> bool:
        world.calls.append(("row_reach", (ns, role)))
        return world.admin

    monkeypatch.setattr(covering.documents, "section_slice", section_slice)
    monkeypatch.setattr(covering.memory_links, "indexed_files", indexed_files)
    monkeypatch.setattr(covering.authz, "row_reach", row_reach)
    monkeypatch.setattr(covering.code_readers, "readable_repo", readable_repo)
    monkeypatch.setattr(covering.namespace_membership, "taken_up_document_namespaces", taken_up)
    monkeypatch.setattr(covering, "readable_namespaces", readable)
    monkeypatch.setattr(covering.document_anchors, "covering_candidates", candidates)
    monkeypatch.setattr(covering, "page_rows", page_rows)
    monkeypatch.setattr(marks_read, "marks_for", marks_for)
    monkeypatch.setattr(marks_read, "served", served)
    monkeypatch.setattr(covering.check_state, "check_states", check_states)
    monkeypatch.setattr(covering.pg, "enabled", lambda: world.postgres)
    monkeypatch.setattr(covering.pg_documents, "serving", serving)
    monkeypatch.setattr(covering.memory_links, "symbol_definitions", definitions)
    monkeypatch.setattr(covering.memory_links, "file_candidates", file_definitions)
    return world


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return install(monkeypatch, World())
