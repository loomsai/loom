"""Read a coding tool's SQLite store without changing it, while the tool may be running.

A store the tool is using in WAL mode is read in place under one snapshot; a closed one
is opened `immutable`, which creates no side file, and the result is kept only when the
file did not change during the read. A store held in a way SQLite cannot share (an
exclusive WAL, a rollback journal mid-write) or that changed during the read is copied
to a private temporary directory first, once per run, unless the copy would be too large.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterable
from contextlib import closing, suppress
from pathlib import Path

# not a setting: a copy of a larger store fills the temp disk; close the app instead
_MAX_COPY_BYTES = 2 * 1024**3
# not a setting: a store still changing after this many copies is being written
_COPY_ATTEMPTS = 3
_SIDE_SUFFIXES = ("-wal", "-journal")


class StoreTooLarge(Exception):
    """A store that must be copied to be read, and is over the copy cap or kept changing
    under every copy: the caller prints the line that asks to close the app."""

    def __init__(self, path: Path, size: int) -> None:
        super().__init__(path, size)
        self.path = path
        self.size = size


def _side(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


def _fingerprint(path: Path) -> tuple[object, ...] | None:
    """What changes when a rollback-journal writer commits: size, mtime and the file
    change counter (header bytes 24-27, raised by every commit, so a same-size write
    within one mtime tick is seen), plus whether a journal or WAL exists. None when
    the file cannot be read: that counts as changed."""
    try:
        st = path.stat()
        with path.open("rb") as fh:
            header = fh.read(100)
    except OSError:
        return None
    journal = _side(path, "-journal").exists()
    wal = _side(path, "-wal").exists()
    return (st.st_size, st.st_mtime_ns, header[24:28], journal, wal)


def _side_stats(path: Path) -> tuple[object, ...]:
    out: list[object] = [_fingerprint(path)]
    for suffix in _SIDE_SUFFIXES:
        try:
            st = _side(path, suffix).stat()
            out.append((st.st_size, st.st_mtime_ns))
        except FileNotFoundError:
            out.append(None)
    return tuple(out)


def _connect(path: Path, query: str) -> sqlite3.Connection:
    """A read-only connection; the probe reads the schema so a locked or broken store
    fails here, before `read` runs."""
    conn = sqlite3.connect(path.resolve().as_uri() + query, uri=True, timeout=2.0)
    try:
        conn.execute("PRAGMA query_only=1")
        conn.execute("BEGIN")  # one snapshot for every statement of `read`
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _copy(path: Path, copy: Path, *, label: str, say: Callable[[str], None]) -> None:
    """Copy the store and its WAL or journal to `copy`, again while the store changes
    under the copy. Raises `StoreTooLarge` over the cap, or when every copy changed."""
    size = sum(_size(p) for p in (path, *(_side(path, s) for s in _SIDE_SUFFIXES)))
    if size > _MAX_COPY_BYTES:
        raise StoreTooLarge(path, size)
    from server.cli._transcripts.model import format_bytes

    say(f"copying {path} ({format_bytes(size)}) to read it while {label} holds it")
    for _ in range(_COPY_ATTEMPTS):
        before = _side_stats(path)
        shutil.copyfile(path, copy)
        # The side files there are now, and no copy of one gone since an earlier attempt:
        # SQLite would replay that stale WAL onto the newer main file.
        for suffix in _SIDE_SUFFIXES:
            _side(copy, suffix).unlink(missing_ok=True)
            with suppress(FileNotFoundError):  # gone since `before`: the check below sees it
                shutil.copyfile(_side(path, suffix), _side(copy, suffix))
        if _side_stats(path) == before and before[0] is not None:
            return
    raise StoreTooLarge(path, size)


class StoreCopies:
    """The private copies of the stores a run could not read in place, one per store
    until `close` deletes them: a run over many sessions of one store copies it once and
    reads every session from that snapshot."""

    def __init__(self) -> None:
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._by_store: dict[Path, Path] = {}

    def copy_of(self, path: Path, *, label: str, say: Callable[[str], None]) -> Path:
        """The copy of `path`, made on the first call. Raises `StoreTooLarge`."""
        if (copy := self._by_store.get(path)) is not None:
            return copy
        if self._tmp is None:
            self._tmp = tempfile.TemporaryDirectory(prefix="loom-import-")
        # A folder per store: two stores of one name (a tool's per-workspace stores).
        folder = Path(tempfile.mkdtemp(dir=self._tmp.name))
        copy = folder / path.name
        try:
            _copy(path, copy, label=label, say=say)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)  # a failed copy keeps no disk
            raise
        self._by_store[path] = copy
        return copy

    def close(self) -> None:
        self._by_store.clear()
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None


def read_store[T](
    path: Path,
    read: Callable[[sqlite3.Connection], T],
    *,
    label: str,
    say: Callable[[str], None],
    copies: StoreCopies,
) -> T:
    """`read(conn)` on `path` without writing to it or beside it, else on its copy in
    `copies`. `read` returns plain data, never a cursor: its result may be thrown away
    and `read` run again on a copy. Raises `StoreTooLarge` when a needed copy is over the
    cap."""

    def from_copy() -> T:
        copy = copies.copy_of(path, label=label, say=say)
        # A plain connection: SQLite replays the copied WAL or rolls back a hot journal.
        with closing(sqlite3.connect(copy, timeout=2.0)) as conn:
            conn.execute("PRAGMA query_only=1")
            return read(conn)

    journal = _side(path, "-journal").exists()
    wal = _side(path, "-wal").exists()
    shm = _side(path, "-shm").exists()
    if journal or (wal and not shm):
        return from_copy()
    if wal:
        # The app has the store open: a WAL snapshot keeps its writes out of the read,
        # and only the -shm reader marks change.
        try:
            conn = _connect(path, "?mode=ro")
        except sqlite3.DatabaseError:
            return from_copy()
        with closing(conn):
            return read(conn)
    before = _fingerprint(path)
    try:
        # `immutable` creates no -wal or -shm, but turns off SQLite's locks: a rollback
        # writer committing during the read can hand it torn pages, hence the check.
        with closing(_connect(path, "?mode=ro&immutable=1")) as conn:
            result = read(conn)
    except sqlite3.DatabaseError:
        return from_copy()
    after = _fingerprint(path)
    if before is not None and before == after and not after[3] and not after[4]:
        return result
    return from_copy()


def tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def has_columns(conn: sqlite3.Connection, table: str, cols: Iterable[str]) -> bool:
    """Whether `table` (a name from `tables`, never a caller's value) has every column."""
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    return set(cols) <= have
