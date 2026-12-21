"""The document subject of the follow engine (`anchor_subject.DocumentAnchors`): which
moves raise a part, and how its writes land under the documents' claims.

A defect these fail on: a docstring-only edit or an edit of a member the section does not
cite that marks the section, a rename that came with a docstring edit and marks nothing,
a cited member's edit that marks nothing, a signature edit read as a body edit, a
companion row that raises the document-level part twice, a move written over a row a
write replaced since it was read, a busy document's move lost instead of retried, a
retry cut short that drops the documents it had not written yet, rows checked past the
pass's head (ahead rows) followed back to an older commit, and a lost row a full recheck
covers stamped with the pass's time, which restarts the days it is searched for in other
files."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import pytest

from server.code.app import anchor_follow
from server.code.app import memory_links as code
from server.code.app.anchor_reads import Range
from server.code.app.index.gitrepo import CommitRef
from server.code.domain.anchor import Definition, Link
from server.code.domain.anchor_rows import Move
from server.code.domain.declaration import fingerprint_version
from server.knowledge.app import anchor_subject, mark_writes, source_claims
from server.knowledge.app.anchor_pass import AnchorPassResult
from server.knowledge.app.anchor_subject import DocumentAnchors
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.domain.anchor_check import CURSOR_NS
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row, version_after
from server.knowledge.domain.sections import SectionCol
from server.knowledge.store import document_anchors, document_links, document_marks, document_parses
from tests.unit.source_claims_fake import FakeLeases

ORG, CNS, REPO = "acme", "acme-billing", "0123456789"
BASE, HEAD, AHEAD = "b" * 40, "h" * 40, "f" * 40
DOC = ("docs", "doc://guide.md")
OTHER = ("docs", "doc://other.md")
# a retry cursor holding two documents, and one past RETRY_DOCS_MAX
HELD = [{"docs": [list(DOC), list(OTHER)]}, {"all": True}]


class _Files:
    """The mirror reads a pass makes: definitions by commit, ancestry, ranges, file
    commits."""

    def __init__(self) -> None:
        self.definitions: dict[tuple[str, str, str], Definition] = {}
        self.descends: set[tuple[str, str]] = set()
        self.commits: dict[str, CommitRef] = {}
        self.ranges: dict[tuple[str, str], Range] = {}
        self.wide_ranges = 0

    async def defs(self, commit: str, path: str, name: str) -> list[Definition]:
        d = self.definitions.get((commit, path, name))
        return [d] if d else []

    async def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return (ancestor, descendant) in self.descends

    async def range(self, base: str, head: str) -> Range | None:
        return self.ranges.get((base, head), Range(base, {}))

    async def last_commits(self, base: str, head: str, paths: Sequence[str]) -> dict[str, Any]:
        return {p: self.commits[p] for p in paths if p in self.commits}


class _Cursors:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def read(self, name: str, *, namespace: str) -> str:
        return self.values.get(name, "")

    async def write(self, name: str, value: str, *, namespace: str) -> None:
        self.values[name] = value


def _row(**fields: Any) -> AnchorRow:
    base: dict[str, Any] = {
        "org": ORG,
        "code_namespace": CNS,
        "namespace": DOC[0],
        "source_uri": DOC[1],
        "anchor_key": "k1",
        "section_key": "s1",
        "channel": "inline",
        "kind": "symbol",
        "declared": "src/billing.py#Invoice",
        "repo_id": REPO,
        "tracks": 1,
        "path": "src/billing.py",
        "qualified_name": "Invoice",
        "anchored_path": "src/billing.py",
        "anchored_name": "Invoice",
        "anchored_commit": BASE,
        "checked_commit": BASE,
        "body_hash": "body-0",
        "checked_hash": "body-0",
        "sig_hash": "sig-0",
        "doc_blind_hash": "blind-0",
        "own_hash": "",
        "def_kind": "leaf",
        "fingerprint_version": "v1",
        "start_line": 10,
        "end_line": 30,
    }
    return anchor_row(version=100, **(base | fields))


def _changed(**fields: Any) -> Link:
    base: dict[str, Any] = {
        "path": "src/billing.py",
        "qualified_name": "Invoice",
        "body_hash": "body-0",
        "checked_hash": "body-1",
        "state": "changed",
        "changed_since": HEAD,
        "start_line": 10,
        "end_line": 32,
        "anchored_path": "src/billing.py",
        "anchored_name": "Invoice",
        "checked_sig_hash": "sig-0",
        "checked_doc_blind_hash": "blind-1",
        "checked_own_hash": "",
    }
    return Link(**(base | fields))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    files = _Files()
    cursors = _Cursors()
    stored: dict[tuple[str, str], list[AnchorRow]] = {}
    waves: list[WavePlan] = []
    claims = FakeLeases.install(monkeypatch, heads=False)

    async def for_documents_many(org: str, keys: Any, **_: Any) -> dict[Any, list[AnchorRow]]:
        return {k: stored[k] for k in keys if k in stored}

    async def sections_of_many(org: str, keys: Any, **_: Any) -> dict[Any, list[SectionCol]]:
        return {}

    async def open_of_documents(org: str, keys: Any, **_: Any) -> dict[Any, list[Any]]:
        return {}

    async def replaced(org: str, keys: Any, **_: Any) -> set[Any]:
        return set()  # no live document replaces these

    async def write_wave(plan: WavePlan, *, at: datetime | None = None) -> None:
        waves.append(plan)

    monkeypatch.setattr(document_anchors, "for_documents_many", for_documents_many)
    monkeypatch.setattr(document_parses, "sections_of_many", sections_of_many)
    monkeypatch.setattr(document_marks, "open_of_documents", open_of_documents)
    monkeypatch.setattr(document_links, "replaced", replaced)
    monkeypatch.setattr(mark_writes, "write_wave", write_wave)
    monkeypatch.setattr(code, "link_cursor", cursors.read)
    monkeypatch.setattr(code, "set_link_cursor", cursors.write)
    result = AnchorPassResult()
    subject = DocumentAnchors(ORG, CNS, files, result, head=HEAD, repo_id=REPO)  # type: ignore[arg-type]
    return {
        "files": files,
        "cursors": cursors,
        "stored": stored,
        "waves": waves,
        "claims": claims,
        "subject": subject,
        "result": result,
    }


def _subject(world: dict[str, Any]) -> DocumentAnchors:
    return world["subject"]  # type: ignore[no-any-return]


async def _move(world: dict[str, Any], row: AnchorRow, link: Link) -> WavePlan:
    world["stored"][DOC] = [row]
    await _subject(world).write_moves(ORG, CNS, [Move(row, link)], HEAD)
    (wave,) = world["waves"]
    return wave  # type: ignore[no-any-return]


async def test_a_docstring_only_change_raises_nothing(world: dict[str, Any]) -> None:
    """The docstring-blind print is equal: the baselines advance and no part opens."""
    wave = await _move(world, _row(), _changed(checked_doc_blind_hash="blind-0"))
    assert not wave.marks
    (row,) = wave.anchors
    assert (row["state"], row["body_hash"], row["change_kind"]) == ("fresh", "body-1", "")
    assert _subject(world).counts.doc_only == 1


async def test_a_rename_with_a_docstring_only_edit_raises_a_moved_part(
    world: dict[str, Any],
) -> None:
    """The docstring edit is quiet, the rename it came with is not: the part opens
    `moved`, as for the rename alone."""
    link = _changed(qualified_name="Bill", checked_doc_blind_hash="blind-0")
    wave = await _move(world, _row(), link)
    (t,) = wave.marks.transitions
    (part,) = t.after.parts
    assert (part["state"], part["change_kind"]) == ("moved", "")
    assert part["place"] is not None and part["place"]["name"] == "Bill"
    gone, row = wave.anchors
    assert gone["tombstoned_at"] is not None
    assert (row["state"], row["body_hash"], row["mark_id"]) == ("moved", "body-1", t.after.mark_id)
    assert _subject(world).counts.doc_only == 1


async def test_a_member_only_change_of_a_container_raises_nothing(world: dict[str, Any]) -> None:
    """A class whose own statements are equal and whose changed member the section does
    not cite: quiet."""
    row = _row(def_kind="container", own_hash="own-0", cited_names=["total"])
    world["files"].definitions[(BASE, "src/billing.py", "Invoice")] = Definition(
        "src/billing.py",
        "Invoice",
        "Invoice",
        member_prints=(("total", "t0"), ("tax", "x0")),
    )
    link = _changed(
        checked_own_hash="own-0", checked_member_prints=(("total", "t0"), ("tax", "x1"))
    )
    wave = await _move(world, row, link)
    assert not wave.marks
    assert _subject(world).counts.member_only == 1


async def test_a_cited_member_change_of_a_container_raises_a_body_part(
    world: dict[str, Any],
) -> None:
    row = _row(def_kind="container", own_hash="own-0", cited_names=["tax"])
    world["files"].definitions[(BASE, "src/billing.py", "Invoice")] = Definition(
        "src/billing.py",
        "Invoice",
        "Invoice",
        member_prints=(("total", "t0"), ("tax", "x0")),
    )
    link = _changed(
        checked_own_hash="own-0", checked_member_prints=(("total", "t0"), ("tax", "x1"))
    )
    wave = await _move(world, row, link)
    ((before, after),) = [(t.before, t.after) for t in wave.marks.transitions]
    assert before is None
    (part,) = after.parts
    assert (part["state"], part["change_kind"], part["key"]) == ("changed", "body", "k1")
    assert world["result"].raised == 1


async def test_change_kind_comes_from_the_signature_prints(world: dict[str, Any]) -> None:
    wave = await _move(world, _row(), _changed(checked_sig_hash="sig-1"))
    (t,) = wave.marks.transitions
    assert t.after.parts[0]["change_kind"] == "signature"
    (row,) = wave.anchors
    assert row["change_kind"] == "signature" and row["mark_id"] == t.after.mark_id


async def test_the_part_names_the_commit_and_author_that_changed_its_file(
    world: dict[str, Any],
) -> None:
    world["files"].commits["src/billing.py"] = CommitRef(sha="c" * 40, author="ada", time=1)
    wave = await _move(world, _row(), _changed())
    (t,) = wave.marks.transitions
    (part,) = t.after.parts
    assert (part["first_commit"], part["latest_author"]) == ("c" * 40, "ada")
    assert (t.after.first_commit, t.after.latest_commit_author) == ("c" * 40, "ada")


async def test_a_frontmatter_file_anchors_companion_row_raises_no_move(
    world: dict[str, Any],
) -> None:
    """A per-section row of a frontmatter file anchor raises only `changed`: its
    document-level row raises a move or a removal, once."""
    companion = _row(
        channel="frontmatter", kind="file", qualified_name="", declared="src/billing.py"
    )
    assert _subject(world).part_change(companion, {**companion, "state": "moved"}, None) is None  # type: ignore[arg-type]
    doc_level = _row(
        section_key="",
        channel="frontmatter",
        kind="file",
        qualified_name="",
        declared="src/billing.py",
    )
    change = _subject(world).part_change(doc_level, {**doc_level, "state": "moved"}, None)  # type: ignore[arg-type]
    assert change is not None and change.state == "moved"


async def test_a_move_of_a_row_a_write_replaced_is_dropped(world: dict[str, Any]) -> None:
    """Under the claim the row is read again: a write that replaced it since the pass
    read it wins, and nothing is written for it."""
    row = _row()
    world["stored"][DOC] = [{**row, "version": 101}]
    await _subject(world).write_moves(ORG, CNS, [Move(row, _changed())], HEAD)
    (wave,) = world["waves"]
    assert wave.anchors == [] and not wave.marks


async def test_a_covered_lost_row_keeps_the_time_it_was_lost_at(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full recheck (a force-push) covers every row it finds unchanged. A lost one keeps
    its `checked_at`, which `lost_rows` counts its search days from."""
    lost_at, now = datetime(2025, 1, 1), datetime(2026, 1, 1)
    missing, unresolved, fresh = rows = [
        _row(anchor_key=key, state=state, checked_at=lost_at)
        for key, state in (("k1", "missing"), ("k2", "unresolved"), ("k3", "fresh"))
    ]
    world["stored"][DOC] = rows
    monkeypatch.setattr(anchor_subject, "naive_utc_now_ms", lambda: now)
    await _subject(world).write_covered(ORG, CNS, rows, HEAD)
    (wave,) = world["waves"]
    version = version_after(100, now)
    assert wave.anchors == [
        anchor_row(missing, version=version, covered=1),
        anchor_row(unresolved, version=version, covered=1),
        anchor_row(fresh, version=version, covered=1, checked_commit=HEAD, checked_at=now),
    ]


async def test_a_busy_document_goes_to_the_retry_cursor(world: dict[str, Any]) -> None:
    world["claims"].busy.add(source_claims.claim_name(ORG, *DOC))
    world["stored"][DOC] = [_row()]
    await _subject(world).write_moves(ORG, CNS, [Move(_row(), _changed())], HEAD)
    assert world["waves"] == []
    assert world["result"].busy == 1
    held = await anchor_subject.retry_cursor(ORG, CNS).read()
    assert held == {"docs": [list(DOC)]}


def _busy_two(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """DOC and OTHER each hold one row, which a namespace read returns too."""
    world["stored"] |= {DOC: [_row()], OTHER: [_row(source_uri=OTHER[1])]}

    async def in_namespace(org: str, cns: str) -> list[AnchorRow]:
        return [r for rows in world["stored"].values() for r in rows]

    monkeypatch.setattr(document_anchors, "follow_rows_in_namespace", in_namespace)


@pytest.mark.parametrize("held", HELD)
async def test_a_retry_cut_short_leaves_every_document_on_the_cursor(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, held: dict[str, Any]
) -> None:
    """The pass's deadline or an error stops the recheck: the documents it had not
    written yet are retried next pass, and a cursor past its cap keeps `all`."""
    _busy_two(world, monkeypatch)
    cursor = anchor_subject.retry_cursor(ORG, CNS)
    await cursor.write(held)

    async def cut(*_: Any, **__: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(anchor_follow, "recheck_rows", cut)
    with pytest.raises(TimeoutError):
        await _subject(world).retry_busy(HEAD)
    assert await cursor.read() == held


@pytest.mark.parametrize("held", HELD)
async def test_a_finished_retry_keeps_only_the_documents_still_busy(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, held: dict[str, Any]
) -> None:
    _busy_two(world, monkeypatch)
    cursor = anchor_subject.retry_cursor(ORG, CNS)
    await cursor.write(held)
    rechecked: list[list[str]] = []

    async def recheck(
        subject: DocumentAnchors,
        org: str,
        cns: str,
        head: str,
        files: Any,
        result: Any,
        rows: list[AnchorRow],
        *,
        cover: bool,
    ) -> tuple[set[str], set[str]]:
        """Every row found unchanged: written covered under its document's claim."""
        rechecked.append(sorted(r["source_uri"] for r in rows))
        await subject.write_covered(org, cns, rows, head)
        return set(), set()

    monkeypatch.setattr(anchor_follow, "recheck_rows", recheck)
    world["claims"].busy.add(source_claims.claim_name(ORG, *OTHER))
    await _subject(world).retry_busy(HEAD)
    (wave,) = world["waves"]
    assert [r["source_uri"] for r in wave.anchors] == [DOC[1]]
    assert await cursor.read() == {"docs": [list(OTHER)]}

    world["claims"].busy.clear()
    await _subject(world).retry_busy(HEAD)
    assert rechecked == [[DOC[1], OTHER[1]], [OTHER[1]]]
    assert world["cursors"].values[cursor.name] == ""  # cleared: no pass is owed for it


async def test_ahead_rows_and_owed_baselines_are_left_out(world: dict[str, Any]) -> None:
    """A row checked at a commit past the pass's head (a write that read a fetched tip)
    and a row whose baseline is owed are never followed."""
    world["files"].descends.add((HEAD, AHEAD))
    current = _row(anchor_key="k1", checked_commit=HEAD)
    older = _row(anchor_key="k2", checked_commit=BASE)
    ahead = _row(anchor_key="k3", checked_commit=AHEAD)
    owed = _row(anchor_key="k4", fingerprint_version="")
    kept = await _subject(world)._ready([current, older, ahead, owed])
    assert [r["anchor_key"] for r in kept] == ["k1", "k2"]


async def test_a_pass_with_no_deadline_writes_its_followed_and_parked_rows_in_path_order(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The follow of `BASE..HEAD`, then the retry of the paths that did not parse, with the
    default `until`: each writes its rows in path order, one claim wave each, the head is
    recorded checked and no parked path is left owed."""
    version = fingerprint_version()
    followed = [
        _row(anchor_key=f"f{i}", path=f"src/f{i}.py", fingerprint_version=version)
        for i in (2, 0, 1)
    ]
    parked = [
        _row(anchor_key=f"p{i}", path=f"src/p{i}.py", fingerprint_version=version) for i in (1, 0)
    ]
    world["stored"][DOC] = followed + parked
    world["files"].ranges[BASE, HEAD] = Range(BASE, {r["path"]: r["path"] for r in followed})
    unparsed = anchor_follow.unparsed_cursor(CURSOR_NS, ORG, CNS).name
    world["cursors"].values[unparsed] = json.dumps(sorted(r["path"] for r in parked))
    checked: list[str] = []

    async def rows_for_paths(org: str, cns: str, paths: Any) -> list[AnchorRow]:
        return [r for r in followed + parked if r["path"] in paths]

    async def none(*_: Any, **__: Any) -> list[Any]:
        return []

    async def set_checked_head(org: str, cns: str, head: str, *, mark: str) -> None:
        checked.append(head)

    async def recheck(subject: Any, org: str, cns: str, rows: list[AnchorRow], *_: Any) -> Any:
        """Every row's definition was edited where it is."""
        return [Move(r, _changed(path=r["path"])) for r in rows]

    monkeypatch.setattr(document_anchors, "follow_rows_for_paths", rows_for_paths)
    monkeypatch.setattr(document_anchors, "lost_rows", none)
    monkeypatch.setattr(code, "commits_after", none)
    monkeypatch.setattr(code, "set_checked_head", set_checked_head)
    monkeypatch.setattr(anchor_follow, "_recheck", recheck)
    subject, files, result = _subject(world), world["files"], world["result"]
    await anchor_follow.follow_to(subject, ORG, CNS, BASE, HEAD, files, result)
    await anchor_follow.retry_unparsed(subject, ORG, CNS, HEAD, files, result)
    assert [[(r["anchor_key"], r["state"]) for r in w.anchors] for w in world["waves"]] == [
        [("f0", "changed"), ("f1", "changed"), ("f2", "changed")],
        [("p0", "changed"), ("p1", "changed")],
    ]
    assert checked == [HEAD] and world["cursors"].values[unparsed] == "[]"
    assert world["result"].rechecked == 5
