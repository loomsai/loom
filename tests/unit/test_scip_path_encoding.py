"""A path whose bytes are not UTF-8 is dropped from the window, and every other path
survives it: `git_paths` lists the paths git reported NUL-separated, so a name holding a
newline is carried whole, and drops the names that are not UTF-8 (no tier holds a row
under one), so a file whose path bytes change between two commits is retired under the
old UTF-8 key and a name that stops being UTF-8 is not indexed. A real git repository;
no ClickHouse.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

from tests.unit.test_scip_to_delta_cli import _CONVERTER, _add_doc, _fn, _pb

_HARNESS = _CONVERTER.parent
_LIB = _HARNESS / "lib.sh"
_TS_PROJECTS = _HARNESS / "scip_ts_projects.py"
_MERGE = _HARNESS / "scip_merge_indexes.py"

_VALID = "src/café.ts"  # UTF-8: 63 61 66 c3 a9 2e 74 73
_VALID_BYTES = b"src/caf\xc3\xa9.ts"
_INVALID = b"src/caf\xe9.ts"  # c3 a9 replaced by the single byte e9: not UTF-8

# A project directory whose own name is not UTF-8: the harness names it as argv text,
# a lone surrogate from the surrogate escape Python decodes those bytes with.
_BAD_DIR = b"caf\xe9"
_BAD_DIR_ARG = _BAD_DIR.decode("utf-8", "surrogateescape")
# A second member directory that is also not UTF-8 and decodes with `replace` to the
# same text as _BAD_DIR: the two are one ownership key under `replace`, two under
# `surrogateescape`.
_BAD_DIR_SIBLING = b"caf\xe8"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _put(repo: Path, path: bytes, blob: bytes) -> None:
    """`path` holds `blob` in the index, with no file of that name on disk: macOS cannot
    create a name that is not UTF-8 (EIO), and git reads the entry either way."""
    done = subprocess.run(
        [
            "git",
            "-C",
            os.fsencode(repo),
            b"update-index",
            b"--add",
            b"--cacheinfo",
            b"100644," + blob + b"," + path,
        ],
        capture_output=True,
    )
    assert done.returncode == 0, done.stderr


def _repo_at(tmp_path: Path, name: bytes) -> tuple[Path, str]:
    """A repository whose one commit holds a file at `name` (raw bytes), built in the
    index: no name in these tests ever reaches the filesystem."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    blob = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=b"export const a = 1;\n",
        capture_output=True,
        check=True,
    ).stdout.strip()
    _put(repo, name, blob)
    return repo, _commit(repo, "init")


def _move(repo: Path, old: bytes, new: bytes) -> None:
    """The same blob moves to `new` in the index; the two commits differ by that path."""
    blob = subprocess.run(
        ["git", "-C", os.fsencode(repo), b"rev-parse", b"HEAD:" + old],
        capture_output=True,
        check=True,
    ).stdout.strip()
    done = subprocess.run(
        ["git", "-C", os.fsencode(repo), b"update-index", b"--force-remove", b"--", old],
        capture_output=True,
    )
    assert done.returncode == 0, done.stderr
    _put(repo, new, blob)


def _split(path: Path) -> list[bytes]:
    return [name for name in path.read_bytes().split(b"\0") if name]


def _window(repo: Path, base: str, head: str, out: Path) -> tuple[list[bytes], list[bytes]]:
    """`window_files` over a real repository: the two lists as raw names."""
    out.mkdir(parents=True)
    script = (
        "set -euo pipefail\n"
        f'cd "{repo}"\n'
        f'source "{_LIB}"\n'
        f'window_files "{out}" "{base}" "{head}" "*.ts"\n'
    )
    env = {**os.environ, "PYTHON": sys.executable}
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    assert proc.returncode == 0, proc.stderr
    return _split(out / "changed.txt"), _split(out / "deleted.txt")


def _gits_own(repo: Path, base: str, head: str, diff_filter: str) -> list[bytes]:
    """git's own list for the same window, NUL-separated: what nothing may be missing from."""
    raw = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "core.quotePath=false",
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            f"--diff-filter={diff_filter}",
            "--end-of-options",
            base,
            head,
            "--",
        ],
        check=True,
        capture_output=True,
    ).stdout
    return [name for name in raw.split(b"\0") if name]


def _converter():
    spec = importlib.util.spec_from_file_location("scip_to_delta_encoding", _CONVERTER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ts_projects():
    spec = importlib.util.spec_from_file_location("scip_ts_projects_encoding", _TS_PROJECTS)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _merge():
    spec = importlib.util.spec_from_file_location("scip_merge_indexes_encoding", _MERGE)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _index(tmp_path: Path) -> Path:
    """An index holding src/café.ts and a document whose path is the raw _INVALID bytes
    (`src/cafX.ts` is the same length as _INVALID, so every length prefix still holds
    and python-protobuf refuses the path)."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///nonexistent-checkout"
    _add_doc(index, _VALID, [(_fn("f", "aa"), 0)], [])
    _add_doc(index, "src/cafX.ts", [(_fn("g", "bb"), 0)], [])
    raw = index.SerializeToString()
    assert raw.count(b"src/cafX.ts") == 1
    path = tmp_path / "index.scip"
    path.write_bytes(raw.replace(b"src/cafX.ts", _INVALID))
    return path


def test_a_path_that_stops_being_utf8_is_retired_under_its_old_key(tmp_path: Path) -> None:
    """The window drops the new raw path, which no tier holds a row under, and keeps the
    old one: it is the delta's `deleted_files` (the server retires those rows)."""
    repo, base = _repo_at(tmp_path, _VALID_BYTES)
    _move(repo, _VALID_BYTES, _INVALID)
    head = _commit(repo, "rename the file to a name whose bytes are not UTF-8")

    changed, deleted = _window(repo, base, head, tmp_path / "work")
    assert _gits_own(repo, base, head, "d") == [_INVALID]
    assert changed == []
    assert deleted == _gits_own(repo, base, head, "D") == [_VALID_BYTES]

    conv = _converter()
    assert conv._path_list(str(tmp_path / "work" / "deleted.txt")) == [_VALID]
    assert conv._path_list(str(tmp_path / "work" / "changed.txt")) == []
    assert _ts_projects()._read_lines(tmp_path / "work" / "changed.txt") == []

    delta = conv.convert(str(_index(tmp_path)), set(), [_VALID], "h" * 40, base, source_root="")
    assert delta["deleted_files"] == [_VALID]
    assert delta["files"] == []


def test_the_reverse_change_has_no_row_to_retire(tmp_path: Path) -> None:
    """A path that becomes UTF-8 again: the old name was never indexed, so the window
    drops it from the deletions and converts the new one."""
    repo, base = _repo_at(tmp_path, _INVALID)
    _move(repo, _INVALID, _VALID_BYTES)
    head = _commit(repo, "rename the file to a UTF-8 name")

    changed, deleted = _window(repo, base, head, tmp_path / "work")
    assert changed == [_VALID_BYTES]
    assert deleted == []
    assert _gits_own(repo, base, head, "D") == [_INVALID]
    conv = _converter()
    assert conv._path_list(str(tmp_path / "work" / "deleted.txt")) == []
    delta = conv.convert(str(_index(tmp_path)), {_VALID}, [], "h" * 40, base, source_root="")
    assert delta["deleted_files"] == []
    assert [f["path"] for f in delta["files"]] == [_VALID]


def test_a_deleted_path_holding_a_newline_is_still_listed(tmp_path: Path) -> None:
    """git C-quotes a name holding a newline; a list that drops the quoted line loses
    the deletion, and the server keeps the rows of a file that vanished. The NUL list
    carries the name whole, and it decodes to the key the store holds."""
    repo, base = _repo_at(tmp_path, _VALID_BYTES)
    _move(repo, _VALID_BYTES, b"src/we\nird.ts")
    head = _commit(repo, "rename the file to a name holding a newline")

    changed, deleted = _window(repo, base, head, tmp_path / "work")
    assert changed == [b"src/we\nird.ts"]
    assert deleted == [_VALID_BYTES]
    delta = _converter().convert(
        str(_index(tmp_path)), {"src/we\nird.ts"}, [_VALID], "h" * 40, base, source_root=""
    )
    assert delta["deleted_files"] == [_VALID]


def _module_index(tmp_path: Path, names: list[str]) -> Path:
    """An index of a module below the repository root: its document paths are
    module-relative, and `--path-prefix` puts the module's directory back."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///nonexistent-checkout"
    for i, name in enumerate(names):
        _add_doc(index, name, [(_fn(f"f{i}", "aa"), 0)], [])
    path = tmp_path / "module.scip"
    path.write_bytes(index.SerializeToString())
    return path


def _convert_bytes(tmp_path: Path, index: Path, *extra: bytes) -> dict:
    """`scip_to_delta.py` over a window whose names are raw bytes: the module's
    directory arrives as argv (which Python decodes with `surrogateescape`), the lists
    as the NUL file git wrote."""
    out = tmp_path / "delta.json"
    proc = subprocess.run(
        [
            os.fsencode(sys.executable),
            os.fsencode(_CONVERTER),
            b"--index",
            os.fsencode(index),
            b"--commit",
            b"h" * 40,
            b"--source-root",
            b"",
            *extra,
            b"--dry-run",
            os.fsencode(out),
        ],
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return json.loads(out.read_text())


def test_a_file_under_an_undecodable_project_is_dropped_with_it(
    tmp_path: Path,
) -> None:
    """The module's directory reaches the script as argv text holding a lone surrogate,
    and the window's names under it are not UTF-8: no tier holds a row under them, so the
    lists drop them and the module converts to nothing instead of failing the pass. A run
    over the whole module converts nothing either: every path under it is such a name."""
    changed = tmp_path / "changed.bin"
    changed.write_bytes(_BAD_DIR + b"/a.ts\0")
    deleted = tmp_path / "deleted.bin"
    deleted.write_bytes(_BAD_DIR + b"/gone.ts\0")

    delta = _convert_bytes(
        tmp_path,
        _module_index(tmp_path, ["a.ts", "gone.ts"]),
        b"--path-prefix",
        _BAD_DIR,
        b"--changed-files",
        os.fsencode(changed),
        b"--deleted-files",
        os.fsencode(deleted),
    )
    assert delta["files"] == []
    assert delta["deleted_files"] == []
    whole = _convert_bytes(tmp_path, _module_index(tmp_path, ["a.ts"]), b"--path-prefix", _BAD_DIR)
    assert whole["files"] == [] and whole["deleted_files"] == [] and whole["skipped_files"] == []


def test_merge_keeps_a_document_of_a_member_whose_directory_is_not_utf8(
    tmp_path: Path,
) -> None:
    """The plan names the member as argv text (a surrogate escape), and ownership reads a
    document's raw path in the same spelling: a member whose own name is not UTF-8 owns
    its documents, and the merge passes them on for the converter to decide on."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///repo"
    _add_doc(index, "cafX/a.ts", [(_fn("f", "aa"), 0)], [])
    part = tmp_path / "app.scip"
    # `cafX` is the same length as _BAD_DIR, so every length prefix still holds
    part.write_bytes(index.SerializeToString().replace(b"cafX/", _BAD_DIR + b"/"))

    out = tmp_path / "merged.scip"
    _merge().merge_indexes([part], out, projects=[_BAD_DIR_ARG])
    assert _BAD_DIR + b"/a.ts" in out.read_bytes()


def test_a_member_keeps_only_the_documents_of_its_own_raw_name(tmp_path: Path) -> None:
    """Two member directories whose names are not UTF-8, differing in the one byte that
    `replace` folds to the same U+FFFD: the merge compares raw paths, so a member selected
    alone does not take the other's document — which would advance this member's index
    while the other's rows stayed, or drop its own and leave the index empty."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///repo"
    _add_doc(index, "cafX/a.ts", [(_fn("f", "aa"), 0)], [])
    _add_doc(index, "cafY/b.ts", [(_fn("g", "bb"), 0)], [])
    part = tmp_path / "app.scip"
    # `cafX` and `cafY` are each the same length as _BAD_DIR, so every length prefix holds
    part.write_bytes(
        index.SerializeToString()
        .replace(b"cafX/", _BAD_DIR + b"/")
        .replace(b"cafY/", _BAD_DIR_SIBLING + b"/")
    )

    out = tmp_path / "merged.scip"
    kept = _merge().merge_indexes([part], out, projects=[_BAD_DIR_ARG])

    assert _BAD_DIR + b"/a.ts" in out.read_bytes()
    assert _BAD_DIR_SIBLING not in out.read_bytes()
    # The merge keys its documents on raw bytes and returns that key, so a caller
    # compares a path in one spelling: a stray 0xff byte stays 0xff.
    assert kept == {_BAD_DIR + b"/a.ts"}
