"""Baselines of document anchors: the prints a write could not take (it resolves names on
the index, never on the mirror) or took under other fingerprint rules, hashed at the
commit the anchor was taken at, so a change between the write and the pass is not lost.

A row stays uncovered: the follow's catch-up rechecks it from that commit to the pass's
head once its baseline is taken.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from server.code.app import anchor_follow
from server.code.app import memory_links as code
from server.code.app.anchor_reads import RepoReads
from server.code.app.index.gitrepo import CommitRef
from server.code.domain.anchor import Definition, bare_name, cited_fingerprint, resolve
from server.code.domain.declaration import fingerprint_version
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.app.anchor_subject import DocumentAnchors, Edit
from server.knowledge.domain import marks
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row, tombstones, version_after
from server.knowledge.store import document_anchors

log = logging.getLogger(__name__)

BASELINE_PAGE = 500  # not a setting: rows one page of owed baselines reads
_CANDIDATE_FILES_MAX = 16  # not a setting: files a moved definition is looked for in


async def settle(subject: DocumentAnchors, org: str, cns: str, head: str, *, until: float) -> bool:
    """Hash every row whose baseline is owed or was taken under other fingerprint rules,
    a page at a time, each page's claim waves written under their claims. Stops at
    `until`; True when every page was read. A row whose file does not parse stays owed:
    the pass's errors count it and the log names the file."""
    version = fingerprint_version()
    after: tuple[str, ...] | None = None
    while time.monotonic() < until:
        rows, after = await document_anchors.owed_baselines(
            org, cns, version, after=after, limit=BASELINE_PAGE
        )
        edits = [e for r in rows if (e := await _baseline(subject, r, head, version)) is not None]
        await subject.write_edits(edits, rank={})
        subject.result.baselined += len(edits)
        if after is None:
            return True
    return False


async def _baseline(subject: DocumentAnchors, r: AnchorRow, head: str, version: str) -> Edit | None:
    owed = not r["fingerprint_version"]
    at = r["anchored_commit"] if owed else anchor_follow.baseline_source(r)[0]
    at_head = not at or not await subject.files.has(at)
    if at_head:
        subject.result.errors.append(
            f"baseline {subject.org}/{subject.cns}: {at[:12] or 'no commit'} is not in the"
            " mirror; taken at the pass head"
        )
        at = head
    fields: dict[str, Any] | None
    try:
        if not r["qualified_name"]:
            fields = await _file(subject.files, r, at, owed)
        elif owed:
            fields = await _symbol(subject, r, at)
        else:
            fields = await _rehashed(subject.files, r, at)
    except code.ParseFailed as e:
        where = f"{subject.org}/{subject.cns}"
        log.warning("document anchors: baseline %s did not parse: %s", where, e)
        subject.result.errors.append(f"baseline {where}: did not parse")
        return None
    if fields is None:
        return None
    if at_head:
        subject.result.baselined_at_head += 1
    if fields.get("state") == "changed":
        fields["change_kind"] = marks.change_kind(
            fields.get("sig_hash", ""), fields.get("checked_sig_hash", "")
        )
    now = naive_utc_now_ms()
    new = anchor_row(
        r, version=version_after(r["version"], now), fingerprint_version=version, **fields
    )
    rekeyed = (new["path"], new["qualified_name"]) != (r["path"], r["qualified_name"])
    writes = [*tombstones([r], now, actor=marks.WORKER_ACTOR), new] if rekeyed else [new]
    return Edit(r, writes, subject.part_change(r, new, CommitRef(sha=at, author="", time=0)))


def _prints(d: Definition) -> dict[str, Any]:
    return {
        "body_hash": d.body_hash,
        "checked_hash": d.body_hash,
        "sig_hash": d.sig_hash,
        "checked_sig_hash": d.sig_hash,
        "doc_blind_hash": d.doc_blind_hash,
        "checked_doc_blind_hash": d.doc_blind_hash,
        "own_hash": d.own_hash,
        "checked_own_hash": d.own_hash,
    }


async def _symbol(subject: DocumentAnchors, r: AnchorRow, at: str) -> dict[str, Any]:
    """An owed symbol baseline at `at`: where the definition is there (it may have moved
    since the index the write read), else `unresolved` at `at`, which raises: it resolved
    at the write and its text still cites it."""
    found = await subject.files.defs(at, r["anchored_path"], r["anchored_name"])
    d = found[0] if found else await _resolve_at(subject, r, at)
    if d is None:
        return {"state": "unresolved", "changed_since": at, "checked_commit": at}
    return {
        **_prints(d),
        "path": d.path,
        "qualified_name": d.qualified_name,
        "anchored_path": d.path,
        "anchored_name": d.qualified_name,
        "anchored_hash": d.body_hash,
        "anchored_commit": at,
        "checked_commit": at,
        "start_line": d.start_line,
        "end_line": d.end_line,
    }


async def _resolve_at(subject: DocumentAnchors, r: AnchorRow, at: str) -> Definition | None:
    """The one definition at `at` the anchor's name names, among the files the index
    places that name in: a definition the write resolved may have moved by then."""
    name = r["anchored_name"]
    found = await code.candidates(subject.org, subject.cns, names=[bare_name(name)])
    paths = sorted({c.path for c in found})[:_CANDIDATE_FILES_MAX]
    defs: list[Definition] = []
    for path in paths:
        file = await subject.files.at(at, path)
        defs += file.defs if file is not None else []
    return resolve(name, defs, [r["anchored_path"]])


async def _rehashed(files: RepoReads, r: AnchorRow, at: str) -> dict[str, Any] | None:
    """A symbol baseline taken under other rules, hashed again: the baseline at its source,
    what was last checked at the checked commit. A state the new prints contradict turns:
    fresh or moved with a checked text other than the baseline reads changed, changed
    with both equal reads fresh (or moved). None when the baseline left the mirror."""
    _, path, name = anchor_follow.baseline_source(r)
    base = await files.defs(at, path, name)
    if not base:
        return None
    read_path = r["checked_path"] or r["path"]
    checked = await files.defs(r["checked_commit"] or at, read_path, r["qualified_name"])
    now = checked[0] if checked else base[0]
    fields = {
        **_prints(base[0]),
        "checked_hash": now.body_hash,
        "checked_sig_hash": now.sig_hash,
        "checked_doc_blind_hash": now.doc_blind_hash,
        "checked_own_hash": now.own_hash,
    }
    return fields | _turned(r, base[0].body_hash, now.body_hash)


async def _file(files: RepoReads, r: AnchorRow, at: str, owed: bool) -> dict[str, Any]:
    """A file anchor's baseline: the fingerprint of its cited lines at `at`; `missing` at
    `at` when the file is not there."""
    path = r["anchored_path"] or r["path"] if owed else anchor_follow.baseline_source(r)[1]
    file = await files.at(at, path)
    if file is None:
        return {"state": "missing", "changed_since": at}
    cited = await asyncio.to_thread(cited_fingerprint, file.lines, r["cited_names"])
    if owed:
        return {"body_hash": cited, "checked_hash": cited}
    now = await files.at(r["checked_commit"] or at, r["checked_path"] or r["path"])
    checked = (
        await asyncio.to_thread(cited_fingerprint, now.lines, r["cited_names"]) if now else cited
    )
    return {"body_hash": cited, "checked_hash": checked} | _turned(r, cited, checked)


def _turned(r: AnchorRow, body: str, checked: str) -> dict[str, Any]:
    if r["state"] in ("fresh", "moved") and checked != body:
        return {"state": "changed", "changed_since": r["checked_commit"]}
    if r["state"] == "changed" and checked == body != "":
        anchored = (r["path"], r["qualified_name"]) == (r["anchored_path"], r["anchored_name"])
        return {"state": "fresh" if anchored else "moved", "changed_since": ""}
    return {}
