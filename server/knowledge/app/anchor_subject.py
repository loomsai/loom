"""The follow engine's subject for `loom.document_anchors`: one instance per repository
pass, which reads the rows the engine follows and writes what it decided, marks first.

`head` is the commit the pass rechecks to. Rows a write anchored at a commit that
descends from it ("ahead rows": the writer read a fetched tip the index has not reached)
are left out of every read, as are rows whose baseline is still owed: the follow cannot
compare them, and the baselines step takes them once it has hashed them.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol, cast

from server.code.app import anchor_follow
from server.code.app.anchor_reads import Cursor, MirrorLimits, RepoReads
from server.code.app.index.gitrepo import CommitRef
from server.code.domain.anchor import Link, cited_fingerprint
from server.code.domain.anchor_rows import FileRead, Move
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.app import anchor_lag, mark_writes
from server.knowledge.app.mark_writes import DocKey, MarkWrites, WavePlan
from server.knowledge.domain import marks
from server.knowledge.domain.anchor_check import CHECKED_MARK, CURSOR_NS
from server.knowledge.domain.anchor_rows import (
    AnchorRow,
    anchor_row,
    is_companion,
    tombstones,
    version_after,
)
from server.knowledge.domain.marks import Mark, PartChange, PartState, Place
from server.knowledge.domain.sections import DOCUMENT_KEY, DocSection, from_record
from server.knowledge.store import document_anchors, document_links, document_marks, document_parses
from server.knowledge.store.document_marks import DocIdentity

RETRY_DOCS_MAX = 2_000  # not a setting: busy documents a retry cursor keeps
# not settings: how far a pass searches the mirror for a lost definition (the memory link
# defaults; a document pass does not change when an operator tunes memory links)
MIRROR_LIMITS = MirrorLimits(
    changed_files=5_000,
    naming_files=200,
    changed_files_name="the 5000 changed files a document anchor pass searches",
    naming_files_name="the 200 files naming a lost name it reads",
)


class PassCounts(Protocol):
    """What one repository's pass counts of its writes."""

    rechecked: int
    baselined: int
    baselined_at_head: int
    raised: int
    advanced: int
    returned: int
    busy: int
    errors: list[str]


@dataclass
class QuietCounts:
    """Changes a repository's pass let through without a part, for its pass detail."""

    doc_only: int = 0  # only a docstring changed
    member_only: int = 0  # only members the section does not cite changed


def retry_cursor(org: str, cns: str) -> Cursor[dict[str, Any]]:
    """The documents of a repository whose claim was busy when a pass wrote them."""
    return Cursor(f"retry/{org}/{cns}", {}, namespace=CURSOR_NS)


@dataclass(frozen=True)
class Edit:
    """What one writer decided for one row read without a claim: the rows to write (a
    new version, with a tombstone when its key changed) and the part it raises, if any.
    It is written only while the row is still the version read."""

    row: AnchorRow
    writes: list[AnchorRow]
    change: PartChange | None = None


@dataclass
class _Doc:
    """One document's sections and open code marks, read under its claim."""

    sections: dict[str, DocSection]
    open_marks: dict[str, Mark]


class DocumentAnchors:
    """The follow engine's subject for document anchors in one repository."""

    cursor_namespace = CURSOR_NS
    checked_mark = CHECKED_MARK

    def __init__(
        self,
        org: str,
        cns: str,
        files: RepoReads,
        result: PassCounts,
        *,
        head: str,
        repo_id: str,
    ) -> None:
        self.org, self.cns, self.files, self.result = org, cns, files, result
        self.head, self.repo_id = head, repo_id
        # while the pass follows checked..head: when the index reached head, which each part
        # the follow opens is timed from (a mark lag sample); None in every other leg
        self.lag_from: datetime | None = None
        self.counts = QuietCounts()
        self.uncovered_left = False
        # the documents found busy since the pass began, or since its retry of them began
        self.busy_docs: set[DocKey] = set()

    def key_of(self, row: AnchorRow) -> tuple[str, ...]:
        return document_anchors.key_of(row)

    async def _ready(self, rows: list[AnchorRow]) -> list[AnchorRow]:
        """`rows` but those whose baseline is owed and those checked at a commit that
        descends from the pass's head."""
        out = []
        for r in rows:
            if not r["fingerprint_version"]:
                continue
            ahead = r["checked_commit"] not in ("", self.head) and await self.files.is_ancestor(
                self.head, r["checked_commit"]
            )
            if not ahead:
                out.append(r)
        return out

    async def rows_in_namespace(self, org: str, cns: str) -> list[AnchorRow]:
        return await self._ready(await document_anchors.follow_rows_in_namespace(org, cns))

    async def rows_for_paths(self, org: str, cns: str, paths: Sequence[str]) -> list[AnchorRow]:
        return await self._ready(await document_anchors.follow_rows_for_paths(org, cns, paths))

    async def rows_for_commits(self, org: str, cns: str, commits: Sequence[str]) -> list[AnchorRow]:
        return await self._ready(await document_anchors.follow_rows_for_commits(org, cns, commits))

    async def lost(self, org: str, cns: str, *, days: int) -> list[AnchorRow]:
        return await self._ready(await document_anchors.lost_rows(org, cns, days=days))

    async def uncovered(
        self, org: str, cns: str, head: str, *, after: tuple[str, ...] | None, limit: int
    ) -> tuple[list[AnchorRow], tuple[str, ...] | None]:
        rows, nxt = await document_anchors.uncovered_rows(org, cns, head, after=after, limit=limit)
        self.uncovered_left = nxt is not None
        return await self._ready(rows), nxt

    async def file_reads(
        self,
        org: str,
        cns: str,
        rows: Sequence[tuple[AnchorRow, str]],
        head: str,
        files: RepoReads,
    ) -> list[FileRead | None]:
        """A file anchor's cited lines at `head`; a document's file anchor is declared by
        the document, so a finer anchor never replaces it."""
        out: list[FileRead | None] = []
        for row, path in rows:
            file = await files.at(head, path) if not row["qualified_name"] and path else None
            if file is None:
                out.append(None)
                continue
            cited = await asyncio.to_thread(cited_fingerprint, file.lines, row["cited_names"])
            out.append(FileRead(cited=cited, replaced=False, defined=[]))
        return out

    async def current(self, org: str, moves: Sequence[Move[AnchorRow]]) -> list[Move[AnchorRow]]:
        # whether a row is still the one read is decided under its document's claim
        return list(moves)

    async def write_moves(
        self, org: str, cns: str, moves: Sequence[Move[AnchorRow]], head: str
    ) -> None:
        """The moves of a batch, written as edits under their documents' claims, marks
        first. A document's file anchor is never replaced, so no move drops its row."""
        moved = [m for m in moves if m.link is not None]
        commits = await self._commits(moved, head)
        at = naive_utc_now_ms()
        edits = []
        for m in moved:
            assert m.link is not None
            edits.append(await self._moved(m.row, m.link, commits, head, at))
        await self.write_edits(edits, rank=_ranks(commits))

    async def write_edits(self, edits: Sequence[Edit], *, rank: Mapping[str, int]) -> None:
        """Write `edits` one claim wave of documents at a time: under the wave's claims the
        documents' rows, sections and open marks are read again, an edit whose row a write
        replaced since is dropped, and the parts of the rest are raised into their
        sections' marks, none for a document a live document replaces. A busy document
        goes to the retry cursor."""
        by_doc: dict[DocKey, list[Edit]] = defaultdict(list)
        for e in edits:
            by_doc[(e.row["namespace"], e.row["source_uri"])].append(e)
        if not by_doc:
            return

        async def plan(wave: list[DocKey]) -> WavePlan:
            stored, parses, open_all, replaced = await asyncio.gather(
                document_anchors.for_documents_many(self.org, wave, code_namespaces=[self.cns]),
                document_parses.sections_of_many(self.org, wave),
                document_marks.open_of_documents(self.org, wave),
                document_links.replaced(self.org, wave),
            )
            out = WavePlan()
            for key in wave:
                live = {self.key_of(r): r["version"] for r in stored.get(key, [])}
                kept = [e for e in by_doc[key] if live.get(self.key_of(e.row)) == e.row["version"]]
                if key in replaced:  # its rows advance; it raises nothing while replaced
                    kept = [replace(e, change=None) for e in kept]
                if kept:
                    doc = _Doc(
                        sections={s.key: s for s in from_record(parses.get(key, []))},
                        open_marks={
                            m.section_key: m for m in open_all.get(key, []) if m.cause == "code"
                        },
                    )
                    out.extend(self._marked(key, doc, kept, rank))
            return out

        await self._busy(await mark_writes.for_each_claimed_wave(self.org, by_doc, plan))

    async def write_covered(self, org: str, cns: str, rows: Sequence[AnchorRow], head: str) -> None:
        """`rows`, found unchanged at `head`, written covered above the version read, in
        claim waves; a row a write replaced since is left alone."""
        read = {self.key_of(r): r["version"] for r in rows}
        docs = {(r["namespace"], r["source_uri"]) for r in rows}
        at = naive_utc_now_ms()

        async def plan(wave: list[DocKey]) -> WavePlan:
            found = await document_anchors.for_documents_many(org, wave, code_namespaces=[cns])
            return WavePlan(
                anchors=[
                    anchor_row(
                        r,
                        version=version_after(r["version"], at),
                        covered=1,
                        checked_commit=anchor_follow.checked_at(r, r["state"], head),
                        checked_at=anchor_follow.check_time(r["state"], r["checked_at"], at),
                    )
                    for key in wave
                    for r in found.get(key, [])
                    if read.get(self.key_of(r)) == r["version"]
                ]
            )

        await self._busy(await mark_writes.for_each_claimed_wave(org, docs, plan))

    async def retry_busy(self, head: str) -> None:
        """Recheck the documents a pass found busy, each row from its own checked commit,
        then keep on the cursor only those found busy again. The cursor is rewritten only
        once the recheck is done: one cut short by the pass's deadline or an error leaves
        every document on it."""
        cursor = retry_cursor(self.org, self.cns)
        held = await cursor.read()
        if not held:
            return
        if held.get("all"):
            rows = await self.rows_in_namespace(self.org, self.cns)
        else:
            docs = sorted(_held_docs(held))
            found = await document_anchors.for_documents_many(
                self.org, docs, code_namespaces=[self.cns]
            )
            live = [r for d in docs for r in found.get(d, []) if document_anchors.followed(r)]
            rows = await self._ready(live)
        self.busy_docs.clear()
        await anchor_follow.recheck_rows(
            self, self.org, self.cns, head, self.files, self.result, rows, cover=True
        )
        await _hold(cursor, self.busy_docs)

    async def _busy(self, docs: list[DocKey]) -> None:
        """Keep the documents another writer held for the next pass's retry."""
        if not docs:
            return
        self.result.busy += len(docs)
        self.busy_docs.update(docs)
        cursor = retry_cursor(self.org, self.cns)
        held = await cursor.read()
        if not held.get("all"):
            await _hold(cursor, _held_docs(held) | set(docs))

    async def _commits(
        self, moves: Sequence[Move[AnchorRow]], head: str
    ) -> dict[str, dict[str, CommitRef]]:
        """checked commit -> path -> the newest commit of checked..head that changed it,
        for each move's old and new path: git reads, made before any claim."""
        paths: dict[str, set[str]] = defaultdict(set)
        for m in moves:
            paths[m.row["checked_commit"]].add(m.row["checked_path"] or m.row["path"])
            if m.link is not None:
                paths[m.row["checked_commit"]].add(m.link.path)
        return {
            base: await self.files.last_commits(base, head, sorted(p - {""}))
            for base, p in paths.items()
        }

    async def _moved(
        self,
        r: AnchorRow,
        link: Link,
        commits: dict[str, dict[str, CommitRef]],
        head: str,
        at: datetime,
    ) -> Edit:
        """The rows a move writes (the memory subject's arithmetic) and the part its new
        state raises. A docstring-only or members-only change is never `changed`: its
        baselines advance quietly and the row reads `fresh`, or `moved` when the
        definition left its anchored place, which raises as any move."""
        quiet = link.state == "changed" and await self._quiet_change(r, link)
        relinked = (link.path, link.qualified_name) != (r["path"], r["qualified_name"])
        fields: dict[str, Any] = {
            "path": link.path,
            "qualified_name": link.qualified_name,
            "body_hash": link.body_hash,
            "checked_hash": link.checked_hash,
            "state": link.state,
            "changed_since": link.changed_since,
            "start_line": link.start_line,
            "end_line": link.end_line,
            "carried": int(link.carried),
            "checked_commit": anchor_follow.checked_at(r, link.state, head),
            "covered": 1,
            "checked_path": link.checked_path,
            "checked_at": at,
            "checked_sig_hash": link.checked_sig_hash,
            "checked_doc_blind_hash": link.checked_doc_blind_hash,
            "checked_own_hash": link.checked_own_hash,
            "change_kind": (
                marks.change_kind(r["sig_hash"], link.checked_sig_hash)
                if link.state == "changed" and not quiet
                else ""
            ),
            # a file anchor leaves no former identity: a read matches one by its name
            **anchor_follow.former_of(r, relinked and bool(r["path"] and r["qualified_name"])),
            **anchor_follow.baseline_moved(r, link, head),
        }
        if quiet:
            anchored = (link.path, link.qualified_name) == (r["anchored_path"], r["anchored_name"])
            fields |= {
                "body_hash": link.checked_hash,
                "sig_hash": link.checked_sig_hash,
                "doc_blind_hash": link.checked_doc_blind_hash,
                "own_hash": link.checked_own_hash,
                "state": "fresh" if anchored else "moved",
                "changed_since": "",
            }
        new = anchor_row(r, version=version_after(r["version"], at), **fields)
        found = commits.get(r["checked_commit"], {})
        ref = found.get(link.path) or found.get(r["checked_path"] or r["path"])
        writes = (tombstones([r], at, actor=marks.WORKER_ACTOR) if relinked else []) + [new]
        return Edit(r, writes, self.part_change(r, new, ref))

    async def _quiet_change(self, r: AnchorRow, link: Link) -> bool:
        """A `changed` that raises nothing: only a docstring changed, or only members of a
        container that the section does not cite."""
        if r["doc_blind_hash"] and link.checked_doc_blind_hash == r["doc_blind_hash"]:
            self.counts.doc_only += 1
            return True
        if not (r["def_kind"] == "container" and r["own_hash"]):
            return False
        if link.checked_own_hash != r["own_hash"]:
            return False
        base = await self.files.defs(*anchor_follow.baseline_source(r))
        if not base:
            return False  # the baseline left the mirror: every member counts as changed
        changed = {n for n, _ in set(base[0].member_prints) ^ set(link.checked_member_prints)}
        if changed & set(r["cited_names"]):
            return False
        self.counts.member_only += 1
        return True

    def part_change(self, r: AnchorRow, new: AnchorRow, ref: CommitRef | None) -> PartChange | None:
        """The part a new version of `r` raises: a raise when the anchor is eligible, a
        return when its code is back to the anchored text while its part is open, else
        none. `ref` is the commit that changed its code, when git told."""
        state = new["state"]
        if state == "fresh":
            if not r["mark_id"] or r["state"] == "fresh":
                return None
            state = "returned"
        elif not marks.raises(
            kind=r["kind"],
            tracks=bool(r["tracks"]),
            state=state,
            muted=r["muted_at"] is not None,
            resolvable=bool(r["resolvable"]),
            companion=is_companion(r),
        ):
            return None
        lost = state in anchor_follow.LOST_STATES
        return PartChange(
            key=r["anchor_key"],
            kind=r["kind"],
            def_kind=r["def_kind"],
            channel=r["channel"],
            declared=r["declared"],
            declared_in=r["declared_in"],
            state=cast(PartState, state),
            change_kind=new["change_kind"],
            commit=ref.sha if ref else ("" if state == "returned" else self.head),
            author=ref.author if ref else "",
            place=None if lost else _place(new),
            was=Place(
                path=r["anchored_path"],
                name=r["anchored_name"],
                start_line=r["start_line"],
                end_line=r["end_line"],
            ),
            anchored_commit=r["anchored_commit"],
            repo_id=self.repo_id,
            code_namespace=self.cns,
            row_version=r["version"],
        )

    def _marked(
        self, key: DocKey, doc: _Doc, edits: Sequence[Edit], rank: Mapping[str, int]
    ) -> WavePlan:
        """One document's rows and mark versions: one mark version per section whose parts
        changed, and every row written carries the mark that holds its open part."""
        at = naive_utc_now_ms()
        changes: dict[str, list[PartChange]] = defaultdict(list)
        for e in edits:
            if e.change is not None:
                changes[e.row["section_key"]].append(e.change)
        first = edits[0].row
        identity = DocIdentity(first["agent"], first["user_id"], first["session_id"])
        mw = MarkWrites()
        held = {p["key"]: m.mark_id for m in doc.open_marks.values() for p in marks.open_parts(m)}
        for section_key in sorted(changes):
            before = doc.open_marks.get(section_key)
            after = self._raised(key, doc, section_key, before, changes[section_key], rank, at)
            if after is None:
                continue
            mw.add(self.org, identity, before=before, after=after, actor=marks.WORKER_ACTOR)
            held |= {p["key"]: after.mark_id for p in marks.open_parts(after)}
            self._count(before, after)
        rows = [
            w
            if w["tombstoned_at"] is not None
            else anchor_row(w, version=w["version"], mark_id=held.get(w["anchor_key"], ""))
            for e in edits
            for w in e.writes
        ]
        return WavePlan(marks=mw, anchors=rows)

    def _raised(
        self,
        key: DocKey,
        doc: _Doc,
        section_key: str,
        before: Mark | None,
        changes: list[PartChange],
        rank: Mapping[str, int],
        at: datetime,
    ) -> Mark | None:
        ordered = marks.opening_order(changes, rank)
        sec = doc.sections.get(section_key) if section_key != DOCUMENT_KEY else None
        return marks.raise_parts(
            before,
            ordered,
            namespace=key[0],
            source_uri=key[1],
            cause="code",
            section_key=section_key,
            section_path=tuple(sec.path) if sec else (),
            section_sha256=sec.text_hash if sec else "",
            at=at,
            mark_id=marks.episode_id(
                self.org, key[0], key[1], section_key, "code", marks.opened_by(ordered[0])
            ),
        )

    def _count(self, before: Mark | None, after: Mark) -> None:
        was = {(p["key"], p["opened_at"]): p for p in (before.parts if before else ())}
        for p in after.parts:
            old = was.get((p["key"], p["opened_at"]))
            if old is None:
                self.result.raised += 1
                if self.lag_from is not None:
                    anchor_lag.note_lag((naive_utc_now_ms() - self.lag_from).total_seconds())
            elif p["state"] == "returned" and old["state"] != "returned":
                self.result.returned += 1
            elif p != old:
                self.result.advanced += 1


def _held_docs(held: Mapping[str, Any]) -> set[DocKey]:
    return {(ns, uri) for ns, uri in held.get("docs", [])}


async def _hold(cursor: Cursor[dict[str, Any]], docs: set[DocKey]) -> None:
    """Hold `docs` on a retry cursor, or every document past RETRY_DOCS_MAX; no document
    clears it."""
    if not docs:
        await cursor.clear()
    elif len(docs) > RETRY_DOCS_MAX:
        await cursor.write({"all": True})
    else:
        await cursor.write({"docs": [list(d) for d in sorted(docs)]})


def _place(r: AnchorRow) -> Place:
    return Place(
        path=r["path"], name=r["qualified_name"], start_line=r["start_line"], end_line=r["end_line"]
    )


def _ranks(commits: Mapping[str, Mapping[str, CommitRef]]) -> dict[str, int]:
    return {ref.sha: ref.rank for refs in commits.values() for ref in refs.values()}
