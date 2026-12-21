"""The follow engine serves any anchor subject: a subject kept in a list, with no store
and nothing of memories, follows renames, moves, edits and removals in a real git
history, keeps its cursors under its own namespace and records its checked head under
its own mark. A follow or a retry of parked paths given a deadline stops between two
chunks and the next call resumes it, and a row's baseline is taken by the same helpers
for every subject."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import anchor_follow, memory_links
from server.code.app.anchor_reads import MirrorLimits, RepoReads, Turnover
from server.code.domain.anchor import Definition
from server.code.domain.anchor_rows import FileRead, FollowRow, Former, Move
from server.code.domain.declaration import fingerprint_version
from tests.unit.clock_fake import ManualClock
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

    async def follow(subject, org, cns, checked, head, files, result, *, until):
        followed.append((checked, head))
        return True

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

    async def follow(subject, org, cns, checked, head, files, result, *, until):
        # with the subject's checked head as the follow found it
        followed.append((checked, head, state.values["o", CNS, MARK]))
        return True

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
async def test_follow_to_records_no_head_while_the_pass_cut_at_another_head_is_left(
    monkeypatch, state
) -> None:
    followed: list[tuple[str, str]] = []

    async def follow(subject, org, cns, checked, head, files, result, *, until):
        followed.append((checked, head))
        return False  # cut again at `until` with paths of c0..h2 left

    async def has(self, commit):
        return True

    monkeypatch.setattr(anchor_follow, "follow", follow)
    monkeypatch.setattr(RepoReads, "has", has)
    state.values["", NAMESPACE, f"recheck/o/{CNS}"] = '{"head": "h2", "after": "b.py"}'
    files, result = _files(), _Result()
    assert not await anchor_follow.follow_to(_Anchors(), "o", CNS, "c0", "h3", files, result)
    # h2 recorded checked would leave its paths after b.py unfollowed for good
    assert followed == [("c0", "h2")]
    assert ("o", CNS, MARK) not in state.values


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


_ROWS_EDITED = _ROWS.replace("sorted(out)", "sorted(out, reverse=True)")
# five files, each defining one function, and the same five with every function edited
_FIVE = {f"{x}.py": _ROWS.replace("fetch_rows", f"load_{x}") for x in "abcde"}
_FIVE_EDITED = {p: _ROWS_EDITED.replace("fetch_rows", f"load_{p[0]}") for p in _FIVE}


class _Slow(_Anchors):
    """A subject whose every write takes a second of `clock`."""

    def __init__(self, clock: ManualClock, *rows: FollowRow) -> None:
        super().__init__(*rows)
        self.clock = clock

    async def write_moves(self, org: str, cns: str, moves: Any, head: str) -> None:
        await super().write_moves(org, cns, moves, head)
        self.clock.advance(1)


@pytest.fixture
def clock(monkeypatch) -> ManualClock:
    """The clock the engine's `until` is read against; two paths to a chunk, so five paths
    take three."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(anchor_follow, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(anchor_follow, "_PATHS_PER_WRITE", 2)
    return clock


async def _five_edited(repo: _Repo) -> tuple[str, str, list[FollowRow]]:
    """The commit of `_FIVE`, the one that edits them all, and an anchor on each function."""
    c0, c1 = repo.commit(_FIVE), repo.commit(_FIVE_EDITED)
    return c0, c1, [await _anchor(c0, p, f"load_{p[0]}") for p in _FIVE]


@pytest.mark.asyncio
async def test_a_follow_cut_at_until_resumes_at_the_next_chunk_and_records_the_head_last(
    monkeypatch, tmp_path, state, clock
) -> None:
    c0, c1, rows = await _five_edited(_Repo(tmp_path, monkeypatch))
    cut, files, progress = _Slow(clock, *rows), _files(), ("", NAMESPACE, f"recheck/o/{CNS}")
    # the deadline passes during the second chunk: that chunk completes, the third waits
    assert not await anchor_follow.follow_to(cut, "o", CNS, c0, c1, files, _Result(), until=1001.5)
    assert [m.row["path"] for m in cut.written] == ["a.py", "b.py", "c.py", "d.py"]
    assert json.loads(state.values[progress]) == {"head": c1, "after": "d.py"}
    assert ("o", CNS, MARK) not in state.values
    # a call that starts past `until` still completes a chunk: here the last one, so it
    # records the head, and says the deadline passed
    assert not await anchor_follow.follow_to(cut, "o", CNS, c0, c1, files, _Result(), until=1001.5)
    assert [m.row["path"] for m in cut.written][4:] == ["e.py"]
    assert (state.values[progress], state.values["o", CNS, MARK]) == ("", c1)
    # with no `until`, one call writes the same moves, in the same order
    state.values.clear()
    whole = _Anchors(*rows)
    assert await anchor_follow.follow_to(whole, "o", CNS, c0, c1, _files(), _Result())
    assert whole.written == cut.written
    assert {m.link.state for m in whole.written if m.link} == {"changed"}
    assert (state.values[progress], state.values["o", CNS, MARK]) == ("", c1)


@pytest.mark.asyncio
async def test_a_pass_cut_at_another_head_that_ends_past_until_records_that_head_and_stops(
    monkeypatch, tmp_path, state, clock
) -> None:
    repo = _Repo(tmp_path, monkeypatch)
    c0, c1, rows = await _five_edited(repo)
    subject, progress = _Slow(clock, *rows), ("", NAMESPACE, f"recheck/o/{CNS}")
    assert not await anchor_follow.follow_to(
        subject, "o", CNS, c0, c1, _files(), _Result(), until=1001.5
    )
    # the index moves on before the next call, whose deadline passes in the last chunk of c0..c1
    c2 = repo.commit({"a.py": _FIVE_EDITED["a.py"].replace("return", "return list")})
    files = _files()
    assert not await anchor_follow.follow_to(
        subject, "o", CNS, c0, c2, files, _Result(), until=1002.5
    )
    assert [m.row["path"] for m in subject.written] == ["a.py", "b.py", "c.py", "d.py", "e.py"]
    assert (state.values[progress], state.values["o", CNS, MARK]) == ("", c1)
    # nothing of c1..c2 is followed past `until`: every row is still checked at c1
    assert {r["checked_commit"] for r in subject.rows} == {c1}
    # the next call follows c1..c2 from the head recorded, within its deadline
    assert await anchor_follow.follow_to(subject, "o", CNS, c1, c2, files, _Result(), until=1004.5)
    assert [m.row["path"] for m in subject.written][5:] == ["a.py"]
    assert state.values["o", CNS, MARK] == c2


def _counted_ranges(monkeypatch) -> list[tuple[str, str]]:
    """The ranges the engine diffs from here on, one entry per git read."""
    ranges: list[tuple[str, str]] = []
    kept_paths = memory_links.kept_paths

    async def counted(org, cns, base, head):
        ranges.append((base, head))
        return await kept_paths(org, cns, base, head)

    monkeypatch.setattr(memory_links, "kept_paths", counted)
    return ranges


@pytest.mark.asyncio
async def test_a_retry_cut_at_until_leaves_the_paths_it_did_not_reach_parked_for_the_next_call(
    monkeypatch, tmp_path, state, clock
) -> None:
    c0, c1, rows = await _five_edited(_Repo(tmp_path, monkeypatch))
    # hashed under other rules: its path stays parked until a re-hash brings it to these
    rows[0] = rows[0] | {"fingerprint_version": "older-rules"}
    parked = ("", NAMESPACE, f"unparsed/o/{CNS}")
    state.values[parked] = json.dumps(list(_FIVE))
    subject = _Slow(clock, *rows)
    # the deadline passes during the first chunk (a.py, b.py): it completes, the rest waits
    await anchor_follow.retry_unparsed(subject, "o", CNS, c1, _files(), _Result(), until=1000.5)
    assert [m.row["path"] for m in subject.written] == ["b.py"]
    assert json.loads(state.values[parked]) == ["a.py", "c.py", "d.py", "e.py"]
    ranges = _counted_ranges(monkeypatch)
    # with no `until`, the next call rechecks every parked path, two chunks of them
    await anchor_follow.retry_unparsed(subject, "o", CNS, c1, _files(), _Result())
    assert [m.row["path"] for m in subject.written] == ["b.py", "c.py", "d.py", "e.py"]
    assert {m.link.state for m in subject.written if m.link} == {"changed"}
    assert json.loads(state.values[parked]) == ["a.py"]
    assert ranges == [(c0, c1)]  # both chunks hold rows checked at c0: diffed once


@pytest.mark.asyncio
async def test_a_cut_retry_starts_after_the_last_path_it_reached_past_paths_that_stay_parked(
    monkeypatch, tmp_path, state, clock
) -> None:
    c0, c1, rows = await _five_edited(_Repo(tmp_path, monkeypatch))
    # a.py and b.py, the first chunk, stay parked until a re-hash brings them to these rules
    for i in (0, 1):
        rows[i] = rows[i] | {"fingerprint_version": "older-rules"}
    parked, after = ("", NAMESPACE, f"unparsed/o/{CNS}"), ("", NAMESPACE, f"unparsed_after/o/{CNS}")
    state.values[parked] = json.dumps(list(_FIVE))
    subject, ranges = _Slow(clock, *rows), _counted_ranges(monkeypatch)

    async def retry(until: float) -> list[str]:
        """The paths of the moves one call writes, each call with its own reads."""
        known = len(subject.written)
        await anchor_follow.retry_unparsed(subject, "o", CNS, c1, _files(), _Result(), until=until)
        return [m.row["path"] for m in subject.written[known:]]

    # one chunk a call: the first is the chunk that stays parked, its rows not diffed
    assert (await retry(1000.5), ranges) == ([], [])
    assert json.loads(state.values[after]) == "b.py"
    # the next starts after it, not again at a.py
    assert (await retry(1001.5), ranges) == (["c.py", "d.py"], [(c0, c1)])
    assert json.loads(state.values[parked]) == ["a.py", "b.py", "e.py"]
    assert json.loads(state.values[after]) == "d.py"
    # with no deadline: from e.py round to a.py and b.py, then the start is forgotten
    assert await retry(math.inf) == ["e.py"]
    assert json.loads(state.values[parked]) == ["a.py", "b.py"]
    assert state.values[after] == ""


@pytest.mark.asyncio
async def test_a_retry_in_chunks_leaves_the_rows_and_parked_paths_of_one_read_of_them_all(
    monkeypatch, tmp_path, state, clock
) -> None:
    repo = _Repo(tmp_path, monkeypatch)
    two = _ROWS.replace("fetch_rows", "load_b") + "\n\n" + _ROWS.replace("fetch_rows", "load_z")
    c0 = repo.commit(
        {"a.py": _FIVE["a.py"], "b.py": two, "m.py": _ROWS.replace("fetch_rows", "load_m")}
    )
    git(tmp_path, "mv", "b.py", "z.py")
    c1 = repo.commit({"a.py": _FIVE_EDITED["a.py"]})
    c2 = repo.commit({"m.py": _ROWS_EDITED.replace("fetch_rows", "load_m")})
    rows = [
        await _anchor(c0, "a.py", "load_a"),
        # the first chunk (a.py, b.py) moves it onto z.py, a path of the second
        await _anchor(c0, "b.py", "load_b"),
        await _anchor(c1, "m.py", "load_m"),
        # hashed under other rules: z.py stays parked
        await _anchor(c1, "z.py", "load_z") | {"fingerprint_version": "older-rules"},
    ]
    unparsed = ("", NAMESPACE, f"unparsed/o/{CNS}")
    state.values[unparsed] = json.dumps(["a.py", "b.py", "m.py", "z.py"])
    chunked = _Anchors(*rows)
    await anchor_follow.retry_unparsed(chunked, "o", CNS, c2, _files(), _Result())
    # one read of every parked row, as a retry that reads them all at once makes it
    whole = _Anchors(*rows)
    every = await whole.rows_for_paths("o", CNS, ["a.py", "b.py", "m.py", "z.py"])
    still, _ = await anchor_follow.recheck_rows(whole, "o", CNS, c2, _files(), _Result(), every)
    # the same moves: the second chunk does not read again the row the first moved onto z.py
    assert (chunked.written, chunked.rows) == (whole.written, whole.rows)
    assert [(r["path"], r["state"]) for r in chunked.rows] == [
        ("a.py", "changed"),
        ("z.py", "moved"),
        ("m.py", "changed"),
        ("z.py", "fresh"),
    ]
    assert json.loads(state.values[unparsed]) == sorted(still) == ["z.py"]


@pytest.mark.asyncio
async def test_a_rehash_reads_a_rows_baseline_and_its_last_check_under_these_rules(
    monkeypatch, tmp_path, state
) -> None:
    repo = _Repo(tmp_path, monkeypatch)
    c0 = repo.commit({"a.py": _KEEP + "\n\n" + _ROWS})
    c1 = repo.commit({"a.py": _KEEP + "\n\n" + _ROWS_EDITED})
    c2 = repo.commit({"a.py": _KEEP})
    before, edited = (
        await _defined(c0, "a.py", "fetch_rows"),
        await _defined(c1, "a.py", "fetch_rows"),
    )
    # anchored at c0, last checked at c1: the baseline there, the checked text here
    row = await _anchor(c0, "a.py", "fetch_rows") | {"checked_commit": c1}
    assert await anchor_follow.rehashed_prints(_files(), row, c0) == (before, edited)
    # last checked at a commit that no longer holds it: the baseline stands for both
    gone = row | {"checked_commit": c2}
    assert await anchor_follow.rehashed_prints(_files(), gone, c0) == (before, before)
    # read where the baseline is gone
    assert await anchor_follow.rehashed_prints(_files(), row, c2) is None
    assert anchor_follow.baseline_prints(before) == {
        "body_hash": before.body_hash,
        "checked_hash": before.body_hash,
        "sig_hash": before.sig_hash,
        "checked_sig_hash": before.sig_hash,
        "doc_blind_hash": before.doc_blind_hash,
        "checked_doc_blind_hash": before.doc_blind_hash,
        "own_hash": before.own_hash,
        "checked_own_hash": before.own_hash,
    }


@pytest.mark.asyncio
async def test_a_name_resolves_at_a_commit_in_the_files_the_index_places_it_in(
    monkeypatch, tmp_path, state
) -> None:
    repo = _Repo(tmp_path, monkeypatch)
    c0 = repo.commit({"a.py": _KEEP + "\n\n" + _ROWS})
    c1 = repo.commit({"a.py": _KEEP, "b.py": _ROWS})
    before, moved = (
        await _defined(c0, "a.py", "fetch_rows"),
        await _defined(c1, "b.py", "fetch_rows"),
    )

    async def candidates(org, cns, *, names=None, qualified_names=None):
        assert names == ["fetch_rows"]
        return [before, moved]  # the index places the name in both files

    monkeypatch.setattr(memory_links, "candidates", candidates)
    files, name = _files(), "fetch_rows"
    assert await anchor_follow.resolve_at(files, "o", CNS, name, "a.py", c0) == before
    assert await anchor_follow.resolve_at(files, "o", CNS, name, "a.py", c1) == moved
