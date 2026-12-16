"""`read_store` reads a coding tool's SQLite store without writing to it or beside it:
in place under a WAL snapshot while the tool runs, `immutable` when it is closed (kept
only when the file did not change), and from a private copy, after printing its size,
when neither is safe; a copy over the cap is refused with the line to close the app, and
a copy holds no side file the store no longer has."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from server.cli._transcripts import sqlite_read
from server.cli._transcripts.model import ScanContext, guarded
from server.cli._transcripts.sqlite_read import StoreCopies, StoreTooLarge, read_store


def _make(path: Path, *, wal: bool = False, rows: int = 3) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        conn.executemany("INSERT INTO t (v) VALUES (?)", [(f"v{i}",) for i in range(rows)])
        conn.commit()
    return path


def _rows(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT v FROM t ORDER BY id")]


def _state(folder: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}


@pytest.fixture
def said() -> Iterator[list[str]]:
    yield []


@pytest.fixture
def copies() -> Iterator[StoreCopies]:
    store = StoreCopies()
    yield store
    store.close()


def test_closed_wal_db_reads_immutable_without_side_files(
    tmp_path: Path, said: list[str], copies: StoreCopies
) -> None:
    db = _make(tmp_path / "s" / "store.db", wal=True)
    before = _state(db.parent)
    assert sorted(before) == ["store.db"]  # a closed WAL store leaves no -wal or -shm
    assert read_store(db, _rows, label="App", say=said.append, copies=copies) == ["v0", "v1", "v2"]
    assert _state(db.parent) == before and said == []


def test_running_wal_db_reads_in_place_without_new_files(
    tmp_path: Path, said: list[str], copies: StoreCopies
) -> None:
    db = _make(tmp_path / "s" / "store.db", wal=True)
    with closing(sqlite3.connect(db)) as app:
        app.execute("PRAGMA wal_autocheckpoint=0")
        app.execute("INSERT INTO t (v) VALUES ('live')")
        app.commit()
        names = sorted(p.name for p in db.parent.iterdir())
        assert names == ["store.db", "store.db-shm", "store.db-wal"]
        db_bytes, wal_bytes = db.read_bytes(), (db.parent / "store.db-wal").read_bytes()
        got = read_store(db, _rows, label="App", say=said.append, copies=copies)
        assert got == ["v0", "v1", "v2", "live"]
        assert sorted(p.name for p in db.parent.iterdir()) == names
        assert db.read_bytes() == db_bytes
        assert (db.parent / "store.db-wal").read_bytes() == wal_bytes
    assert said == []


def test_locked_exclusive_db_is_copied_after_printing_size(
    tmp_path: Path, said: list[str], copies: StoreCopies
) -> None:
    """A WAL store an app holds in exclusive locking mode keeps no -shm: it cannot be
    shared, so it is copied, after a line that names its size."""
    db = _make(tmp_path / "s" / "store.db", wal=True)
    with closing(sqlite3.connect(db)) as app:
        app.execute("PRAGMA locking_mode=EXCLUSIVE")
        app.execute("PRAGMA wal_autocheckpoint=0")
        app.execute("INSERT INTO t (v) VALUES ('held')")
        app.commit()
        assert (db.parent / "store.db-wal").exists()
        assert not (db.parent / "store.db-shm").exists()
        before = _state(db.parent)
        got = read_store(db, _rows, label="App", say=said.append, copies=copies)
        assert _state(db.parent) == before
    assert got == ["v0", "v1", "v2", "held"]
    assert len(said) == 1 and said[0].startswith(f"copying {db} (")
    assert said[0].endswith("to read it while App holds it")


def test_rollback_writer_holding_exclusive_is_copied(
    tmp_path: Path, said: list[str], copies: StoreCopies
) -> None:
    """A rollback-journal writer mid-transaction: the copy rolls its hot journal back,
    so the read sees the last commit and nothing of the open write."""
    db = _make(tmp_path / "s" / "store.db")
    with closing(sqlite3.connect(db, isolation_level=None)) as app:
        app.execute("BEGIN EXCLUSIVE")
        app.execute("INSERT INTO t (v) VALUES ('uncommitted')")
        assert (db.parent / "store.db-journal").exists()
        before = _state(db.parent)
        got = read_store(db, _rows, label="App", say=said.append, copies=copies)
        assert _state(db.parent) == before
        app.execute("ROLLBACK")
    assert got == ["v0", "v1", "v2"]
    assert len(said) == 1 and said[0].startswith("copying ")


def test_copy_over_cap_is_skipped_with_close_message(
    tmp_path: Path, said: list[str], copies: StoreCopies, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make(tmp_path / "s" / "store.db")
    (db.parent / "store.db-journal").write_bytes(b"")
    monkeypatch.setattr(sqlite_read, "_MAX_COPY_BYTES", 10)
    with pytest.raises(StoreTooLarge) as err:
        read_store(db, _rows, label="App", say=said.append, copies=copies)
    assert err.value.path == db and err.value.size == db.stat().st_size
    assert said == []
    ctx = ScanContext(tmp_path, {}, "linux", [], say=said.append)
    assert (
        guarded(
            ctx,
            db,
            "App",
            lambda: read_store(db, _rows, label="App", say=said.append, copies=copies),
        )
        is None
    )
    [skipped] = ctx.skipped
    assert skipped.reason.startswith(f"App holds {db} and it is ")
    assert skipped.reason.endswith("; close App and run again")
    assert not list(tmp_path.glob("**/loom-import-*"))


@pytest.mark.parametrize("name", ["a#b.db", "a?b.db", "a%20b.db", "a b.db"])
def test_uri_handles_reserved_characters(
    tmp_path: Path, said: list[str], copies: StoreCopies, name: str
) -> None:
    db = _make(tmp_path / "dir #?%" / name, wal=True)
    assert read_store(db, _rows, label="App", say=said.append, copies=copies) == ["v0", "v1", "v2"]
    assert sorted(p.name for p in db.parent.iterdir()) == [name]


def test_missing_tables_skip_naming_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.cli._transcripts import opencode
    from tests.unit.transcript_source_fixtures import clean_client_env

    home = clean_client_env(monkeypatch, tmp_path)
    _make(home / ".local" / "share" / "opencode" / "opencode.db")
    ctx = ScanContext(home, dict(os.environ), "linux", [], say=lambda _t: None)
    assert list(opencode.scan(ctx)) == []
    [skipped] = ctx.skipped
    assert skipped.path.name == "opencode.db" and skipped.reason == opencode.UNKNOWN


def test_immutable_read_is_redone_from_a_copy_when_the_db_changes(
    tmp_path: Path, said: list[str], copies: StoreCopies
) -> None:
    """A rollback-journal app commits between the immutable open and close: that read
    may hold torn pages, so it is thrown away and the store read again from a copy."""
    db = _make(tmp_path / "s" / "store.db")
    calls = []

    def read(conn: sqlite3.Connection) -> list[str]:
        calls.append(1)
        if len(calls) == 1:
            with closing(sqlite3.connect(db)) as app:
                app.execute("INSERT INTO t (v) VALUES ('committed meanwhile')")
                app.commit()
        return _rows(conn)

    assert (
        read_store(db, read, label="App", say=said.append, copies=copies)[-1]
        == "committed meanwhile"
    )
    assert len(calls) == 2 and len(said) == 1 and said[0].startswith("copying ")


def test_immutable_read_error_is_redone_from_a_copy(
    tmp_path: Path, said: list[str], copies: StoreCopies
) -> None:
    db = _make(tmp_path / "s" / "store.db")
    calls = []

    def read(conn: sqlite3.Connection) -> list[str]:
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.DatabaseError("database disk image is malformed")
        return _rows(conn)

    assert read_store(db, read, label="App", say=said.append, copies=copies) == ["v0", "v1", "v2"]
    assert len(calls) == 2 and said[0].startswith("copying ")


def test_same_size_write_within_one_mtime_tick_is_seen(
    tmp_path: Path, said: list[str], copies: StoreCopies
) -> None:
    """A commit that keeps the size and, on a coarse clock, the mtime still moves the
    file change counter: the read is redone from a copy."""
    db = _make(tmp_path / "s" / "store.db")
    st = db.stat()
    calls = []

    def read(conn: sqlite3.Connection) -> list[str]:
        calls.append(1)
        if len(calls) == 1:
            with closing(sqlite3.connect(db)) as app:
                app.execute("UPDATE t SET v = 'w0' WHERE v = 'v0'")
                app.commit()
            os.utime(db, ns=(st.st_atime_ns, st.st_mtime_ns))
            assert db.stat().st_size == st.st_size
        return _rows(conn)

    assert read_store(db, read, label="App", say=said.append, copies=copies)[0] == "w0"
    assert len(calls) == 2 and said[0].startswith("copying ")


def test_a_wal_gone_between_copies_leaves_no_stale_copy(
    tmp_path: Path, said: list[str], copies: StoreCopies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store changes under the first copy: its app checkpointed and closed, so the
    WAL is gone and the main file holds other pages. The second copy takes the main file
    alone; the first copy's WAL, replayed onto it, would hand back the old pages."""
    app_dir, held = tmp_path / "app", tmp_path / "held"
    db = _make(app_dir / "store.db", wal=True)
    with closing(sqlite3.connect(db)) as app:
        app.execute("PRAGMA wal_autocheckpoint=0")
        app.execute("INSERT INTO t (v) VALUES ('in the wal')")
        app.commit()
        held.mkdir()
        for name in ("store.db", "store.db-wal"):  # a WAL with no -shm: copied to be read
            (held / name).write_bytes((app_dir / name).read_bytes())
    store = held / "store.db"
    later = _make(tmp_path / "later" / "store.db", rows=2)
    real = sqlite_read._side_stats
    calls = []

    def side_stats(path: Path) -> tuple[object, ...]:
        calls.append(1)
        if len(calls) == 2:  # after the first copy
            later.replace(store)
            (held / "store.db-wal").unlink()
        return real(path)

    monkeypatch.setattr(sqlite_read, "_side_stats", side_stats)
    assert read_store(store, _rows, label="App", say=said.append, copies=copies) == ["v0", "v1"]
    assert len(calls) == 4 and len(said) == 1


def test_a_store_is_copied_once_and_the_copy_deleted_at_close(
    tmp_path: Path, said: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make(tmp_path / "s" / "store.db")
    (db.parent / "store.db-journal").write_bytes(b"")  # a journal left by a crash
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    copies = StoreCopies()
    try:
        for _ in range(3):
            got = read_store(db, _rows, label="App", say=said.append, copies=copies)
            assert got == ["v0", "v1", "v2"]
        [run_dir] = tmp.glob("loom-import-*")
        [copy] = run_dir.glob("*/store.db")  # one copy, made by the first read
        assert copy.is_file() and len(said) == 1
    finally:
        copies.close()
    assert list(tmp.iterdir()) == []
