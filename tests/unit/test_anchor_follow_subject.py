"""The follow engine serves any anchor subject: a subject kept in a list, with no store
and nothing of memories, follows renames, moves, edits and removals in a real git
history, keeps its cursors under its own namespace and records its checked head under
its own mark."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import anchor_follow, memory_links
from server.code.app.anchor_reads import MirrorLimits, RepoReads, Turnover
from server.code.domain.anchor import Definition
from server.code.domain.anchor_rows import FileRead, FollowRow, Former, Move
from server.code.domain.declaration import fingerprint_version
from tests.unit.git_repo import git

CNS = "code-a"
NAMESPACE = "test_anchors"
MARK = "test_anchors_checked"


class _Anchors:
    """An anchor table kept in a list: each write replaces the row it read with the
    row the move makes, as a subject writes it with the engine's helpers."""

    cursor_namespace = NAMESPACE
    checked_mark = MARK

    def __init__(self, *rows: FollowRow) -> None:
        self.rows = list(rows)
        self.written: list[Move[FollowRow]] = []
        self.next_page: tuple[str, ...] | None = None

    def key_of(self, row: FollowRow) -> tuple[str, ...]:
        return row["path"], row["qualified_name"]

    async def rows_in_namespace(self, org: str, cns: str) -> list[FollowRow]:
        return list(self.rows)

    async def rows_for_paths(self, org: str, cns: str, paths: Any) -> list[FollowRow]:
        return [r for r in self.rows if r["path"] in paths]

    async def rows_for_commits(self, org: str, cns: str, commits: Any) -> list[FollowRow]:
        return [r for r in self.rows if r["checked_commit"] in commits]

    async def lost(self, org: str, cns: str, *, days: int) -> list[FollowRow]:
        return [r for r in self.rows if r["state"] in anchor_follow.LOST_STATES]

    async def uncovered(
        self, org: str, cns: str, head: str, *, after: Any, limit: int
    ) -> tuple[list[FollowRow], tuple[str, ...] | None]:
        return [], self.next_page

    async def file_reads(
        self, org: str, cns: str, rows: Any, head: str, files: RepoReads
    ) -> list[FileRead | None]:
        return [None] * len(rows)

    async def current(self, org: str, moves: Any) -> list[Move[FollowRow]]:
        return list(moves)

    async def write_moves(self, org: str, cns: str, moves: Any, head: str) -> None:
        for m in moves:
            assert m.link is not None
            self.written.append(m)
            moved = (m.link.path, m.link.qualified_name) != (m.row["path"], m.row["qualified_name"])
            self.rows[self.rows.index(m.row)] = m.row | {
                "path": m.link.path,
                "qualified_name": m.link.qualified_name,
                "state": m.link.state,
                "changed_since": m.link.changed_since,
                "checked_hash": m.link.checked_hash,
                "checked_commit": anchor_follow.checked_at(m.row, m.link.state, head),
                **anchor_follow.former_of(m.row, moved),
            }

    async def write_covered(self, org: str, cns: str, rows: Any, head: str) -> None:
        return None


class _State:
    """loom.code_index_state as a dict: (org, namespace, key) -> value."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str, str], str] = {}

    async def get_state(self, org: str, namespace: str, key: str) -> str:
        return self.values.get((org, namespace, key), "")

    async def set_state(self, org: str, namespace: str, key: str, value: str) -> None:
        self.values[org, namespace, key] = value


@pytest.fixture
def state(monkeypatch) -> _State:
    kept = _State()
    monkeypatch.setattr(memory_links, "CodeRepo", lambda *_: kept)
    return kept


@pytest.fixture(autouse=True)
def _the_index_and_the_mirror_add_nothing(monkeypatch):
    # what the index holds, the mirror's word search and the range's turnover: nothing
    # unless a test says so
    async def no_candidates(org, cns, *, names=None, qualified_names=None):
        return []

    async def containing(self, base, head, literal, *, limit):
        return []

    async def turnover(self, base, head, *, limit):
        return Turnover([], [], [])

    monkeypatch.setattr(memory_links, "candidates", no_candidates)
    monkeypatch.setattr(RepoReads, "containing", containing)
    monkeypatch.setattr(RepoReads, "turnover", turnover)


def _files() -> RepoReads:
    limits = MirrorLimits(5_000, 200, "5000 changed files", "200 files")
    return RepoReads("o", CNS, limits=limits, label="test anchors")


class _Repo:
    """A git repository the subject's code namespace reads, one commit per `commit`."""

    def __init__(self, root: Path, monkeypatch) -> None:
        self.root = root
        git(root, "init", "-q", "-b", "main")
        cfg = SimpleNamespace(git_dir=str(root / ".git"))
        monkeypatch.setattr(memory_links, "repo_for_namespace", lambda org, ns: cfg)

    def commit(self, files: dict[str, str]) -> str:
        """Write `files`, commit them, and return the commit."""
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "c")
        return git(self.root, "rev-parse", "HEAD").strip()


async def _defined(commit: str, path: str, name: str) -> Definition:
    file = await memory_links.parsed("o", CNS, commit, path)
    assert file is not None
    (found,) = [d for d in file.defs if d.name == name]
    return found


async def _anchor(commit: str, path: str, name: str) -> FollowRow:
    """A fresh anchor on `name` in `path`, read and checked at `commit`."""
    d = await _defined(commit, path, name)
    return FollowRow(
        org="o",
        code_namespace=CNS,
        path=path,
        qualified_name=d.qualified_name,
        body_hash=d.body_hash,
        checked_hash=d.body_hash,
        start_line=d.start_line,
        end_line=d.end_line,
        state="fresh",
        checked_commit=commit,
        checked_path="",
        anchored_commit=commit,
        anchored_path=path,
        anchored_hash=d.body_hash,
        anchored_name=d.qualified_name,
        baseline_commit="",
        baseline_path="",
        baseline_name="",
        changed_since="",
        former=[],
        carried=0,
        fingerprint_version=fingerprint_version(),
        version=1,
        covered=1,
    )


class _Result:
    """What a pass counts of the follow."""

    def __init__(self) -> None:
        self.rechecked = 0
        self.errors: list[str] = []


async def _follow(subject: _Anchors, checked: str, head: str) -> list[tuple[str, str, str]]:
    """Follow `checked..head`: (state, path, name) of each move the subject wrote."""
    await anchor_follow.follow(subject, "o", CNS, checked, head, _files(), _Result())
    return [(m.link.state, m.link.path, m.link.qualified_name) for m in subject.written if m.link]


_KEEP = "def keep():\n    return 0\n"
_ROWS = "def fetch_rows(n):\n    out = list(range(n))\n    return sorted(out)\n"


@pytest.mark.asyncio
async def test_a_fake_subject_follows_a_rename(monkeypatch, tmp_path, state) -> None:
    repo = _Repo(tmp_path, monkeypatch)
    c0 = repo.commit({"pkg/a.py": _KEEP + "\n\n" + _ROWS})
    c1 = repo.commit({"pkg/a.py": _KEEP + "\n\n" + _ROWS.replace("fetch_rows", "load_rows")})
    subject = _Anchors(await _anchor(c0, "pkg/a.py", "fetch_rows"))
    renamed = await _defined(c1, "pkg/a.py", "load_rows")
    assert await _follow(subject, c0, c1) == [("moved", "pkg/a.py", renamed.qualified_name)]


@pytest.mark.asyncio
async def test_a_fake_subject_follows_a_move_to_another_file(monkeypatch, tmp_path, state) -> None:
    repo = _Repo(tmp_path, monkeypatch)
    c0 = repo.commit({"pkg/a.py": _KEEP + "\n\n" + _ROWS})
    c1 = repo.commit({"pkg/a.py": _KEEP, "pkg/b.py": _ROWS})
    row = await _anchor(c0, "pkg/a.py", "fetch_rows")
    there = await _defined(c1, "pkg/b.py", "fetch_rows")

    async def candidates(org, cns, *, names=None, qualified_names=None):
        return [there]  # the index holds it where it went

    monkeypatch.setattr(memory_links, "candidates", candidates)
    subject = _Anchors(row)
    assert await _follow(subject, c0, c1) == [("moved", "pkg/b.py", there.qualified_name)]
    (now,) = subject.rows
    assert now["former"] == [
        Former(
            path="pkg/a.py",
            name=row["qualified_name"],
            hash=row["body_hash"],
            baseline_commit=c0,
            baseline_path="pkg/a.py",
            baseline_name=row["qualified_name"],
        )
    ]


@pytest.mark.asyncio
async def test_an_edit_reads_changed_with_the_head_as_changed_since(
    monkeypatch, tmp_path, state
) -> None:
    repo = _Repo(tmp_path, monkeypatch)
    c0 = repo.commit({"pkg/a.py": _ROWS})
    c1 = repo.commit({"pkg/a.py": _ROWS.replace("sorted(out)", "sorted(out, reverse=True)")})
    row = await _anchor(c0, "pkg/a.py", "fetch_rows")
    subject = _Anchors(row)
    assert await _follow(subject, c0, c1) == [("changed", "pkg/a.py", row["qualified_name"])]
    (now,) = subject.rows
    assert (now["changed_since"], now["checked_commit"]) == (c1, c1)


@pytest.mark.asyncio
async def test_a_removed_definition_reads_missing_and_keeps_its_checked_commit(
    monkeypatch, tmp_path, state
) -> None:
    repo = _Repo(tmp_path, monkeypatch)
    c0 = repo.commit({"pkg/a.py": _KEEP + "\n\n" + _ROWS})
    c1 = repo.commit({"pkg/a.py": _KEEP})
    row = await _anchor(c0, "pkg/a.py", "fetch_rows")
    subject = _Anchors(row)
    assert await _follow(subject, c0, c1) == [("missing", "pkg/a.py", row["qualified_name"])]
    (now,) = subject.rows
    assert now["checked_commit"] == c0  # the text it was last read against


@pytest.mark.asyncio
async def test_cursors_are_written_under_the_subjects_namespace(state) -> None:
    subject = _Anchors()
    subject.next_page = ("k",)
    files, result = _files(), _Result()
    await anchor_follow.follow(subject, "o", CNS, "", "h1", files, result)
    await anchor_follow.catch_up(subject, "o", CNS, "h1", files, result, batch=10)
    assert sorted(state.values) == [
        ("", NAMESPACE, f"recheck/o/{CNS}"),
        ("", NAMESPACE, f"seen/o/{CNS}"),
        ("", NAMESPACE, f"unparsed/o/{CNS}"),
    ]
    assert state.values["", NAMESPACE, f"seen/o/{CNS}"] == '{"after": ["k"]}'


@pytest.mark.asyncio
async def test_follow_to_finishes_a_pass_cut_at_another_head_first(monkeypatch, state) -> None:
    followed: list[tuple[str, str]] = []

    async def follow(subject, org, cns, checked, head, files, result):
        followed.append((checked, head))

    async def has(self, commit):
        return True

    monkeypatch.setattr(anchor_follow, "follow", follow)
    monkeypatch.setattr(RepoReads, "has", has)
    state.values["", NAMESPACE, f"recheck/o/{CNS}"] = '{"head": "h2", "after": "b.py"}'
    await anchor_follow.follow_to(_Anchors(), "o", CNS, "c0", "h3", _files(), _Result())
    assert followed == [("c0", "h2"), ("h2", "h3")]
    assert state.values["o", CNS, MARK] == "h3"
    assert ("o", CNS, memory_links.MEMORY_CHECKED) not in state.values


@pytest.mark.asyncio
async def test_follow_to_restarts_in_full_under_the_subjects_mark_after_a_rewrite(
    monkeypatch, state
) -> None:
    followed: list[tuple[str, str, str]] = []

    async def follow(subject, org, cns, checked, head, files, result):
        # with the subject's checked head as the follow found it
        followed.append((checked, head, state.values["o", CNS, MARK]))

    async def has(self, commit):
        return False  # a rewrite took the head the pass was cut at

    monkeypatch.setattr(anchor_follow, "follow", follow)
    monkeypatch.setattr(RepoReads, "has", has)
    state.values["", NAMESPACE, f"recheck/o/{CNS}"] = '{"head": "h2", "after": "b.py"}'
    await anchor_follow.follow_to(_Anchors(), "o", CNS, "c0", "h3", _files(), _Result())
    assert followed == [("", "h3", "")]
    assert state.values["o", CNS, MARK] == "h3"
    assert state.values["", NAMESPACE, f"recheck/o/{CNS}"] == ""
    assert ("o", CNS, memory_links.MEMORY_CHECKED) not in state.values


@pytest.mark.asyncio
async def test_a_row_checked_after_the_range_start_is_followed_from_its_own_commit(
    monkeypatch, tmp_path, state
) -> None:
    # checked at B; the anchor was made at C; B..H names q.py, which p.py became, but
    # not p.py: only C..H says where it went
    repo = _Repo(tmp_path, monkeypatch)
    b = repo.commit({"keep.py": _KEEP})
    c = repo.commit({"p.py": _ROWS})
    git(tmp_path, "mv", "p.py", "q.py")
    h = repo.commit({"q.py": _ROWS.replace("sorted(out)", "sorted(out, reverse=True)")})
    row = await _anchor(c, "p.py", "fetch_rows")
    subject = _Anchors(row)
    followed = await _follow(subject, b, h)
    assert [(state_, path) for state_, path, _ in followed] == [("changed", "q.py")]
