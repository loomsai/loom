"""Merge isolated scip-typescript Index files into one index."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest
from google.protobuf.message import DecodeError

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "scip_merge_indexes.py"
_SPEC = importlib.util.spec_from_file_location("scip_merge_indexes", _SCRIPT)
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_VENDOR = _SCRIPT.parent / "vendor"


def _scip_pb2() -> Any:
    if str(_VENDOR) not in sys.path:
        sys.path.insert(0, str(_VENDOR))
    return importlib.import_module("scip_pb2")


def _index_with_docs(relative_paths: list[str], texts: list[str] | None = None) -> bytes:
    scip_pb2 = _scip_pb2()
    idx = scip_pb2.Index()
    idx.metadata.project_root = "file:///repo"
    for i, path in enumerate(relative_paths):
        doc = idx.documents.add()
        doc.relative_path = path
        if texts is not None:
            doc.text = texts[i]
    return idx.SerializeToString()


def test_merge_concatenates_documents_and_skips_empty_parts(tmp_path: Path) -> None:
    a = tmp_path / "a.scip"
    b = tmp_path / "b.scip"
    empty = tmp_path / "empty.scip"
    a.write_bytes(_index_with_docs(["packages/app/src/a.ts"]))
    b.write_bytes(_index_with_docs(["packages/lib/src/b.ts"]))
    empty.write_bytes(b"")
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([a, empty, b], out)
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    assert merged.metadata.project_root == "file:///repo"
    assert [d.relative_path for d in merged.documents] == [
        "packages/app/src/a.ts",
        "packages/lib/src/b.ts",
    ]


def test_merge_of_only_empty_files_is_zero_bytes(tmp_path: Path) -> None:
    empty = tmp_path / "empty.scip"
    empty.write_bytes(b"")
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([empty], out)
    assert out.read_bytes() == b""


def test_merge_drops_referenced_documents_in_favor_of_the_owner(tmp_path: Path) -> None:
    dependent = tmp_path / "app.scip"
    owner = tmp_path / "lib.scip"
    # An isolated run on app still follows the reference into lib.
    dependent.write_bytes(
        _index_with_docs(
            ["packages/app/src/a.ts", "packages/lib/src/b.ts"],
            ["from-app", "from-app-ref"],
        )
    )
    owner.write_bytes(_index_with_docs(["packages/lib/src/b.ts"], ["from-lib"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [dependent, owner],
        out,
        projects=["packages/app", "packages/lib"],
    )
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {
        "packages/app/src/a.ts": "from-app",
        "packages/lib/src/b.ts": "from-lib",
    }


def test_merge_without_projects_keeps_the_last_copy_of_a_path(tmp_path: Path) -> None:
    first = tmp_path / "first.scip"
    second = tmp_path / "second.scip"
    first.write_bytes(_index_with_docs(["packages/lib/src/b.ts"], ["first"]))
    second.write_bytes(_index_with_docs(["packages/lib/src/b.ts"], ["second"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([first, second], out)
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    assert [d.relative_path for d in merged.documents] == ["packages/lib/src/b.ts"]
    assert merged.documents[0].text == "second"


def test_merge_prefers_the_longest_project_scope(tmp_path: Path) -> None:
    app = tmp_path / "app.scip"
    widget = tmp_path / "widget.scip"
    app.write_bytes(
        _index_with_docs(
            ["packages/app/src/a.ts", "packages/app/widget/src/w.ts"],
            ["app", "from-app"],
        )
    )
    widget.write_bytes(_index_with_docs(["packages/app/widget/src/w.ts"], ["from-widget"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [app, widget],
        out,
        projects=["packages/app", "packages/app/widget"],
    )
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {
        "packages/app/src/a.ts": "app",
        "packages/app/widget/src/w.ts": "from-widget",
    }


def test_merge_keeps_documents_from_sibling_tsconfigs(tmp_path: Path) -> None:
    """Explicit tsconfigs in one directory share project_scope; unique docs must stay."""
    app = tmp_path / "app.scip"
    test = tmp_path / "test.scip"
    app.write_bytes(_index_with_docs(["packages/app/src/a.ts"], ["from-app"]))
    test.write_bytes(_index_with_docs(["packages/app/src/a.spec.ts"], ["from-test"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [app, test],
        out,
        projects=["packages/app/tsconfig.app.json", "packages/app/tsconfig.test.json"],
    )
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {
        "packages/app/src/a.ts": "from-app",
        "packages/app/src/a.spec.ts": "from-test",
    }


def test_merge_sibling_tsconfigs_keep_the_last_copy_of_an_overlapping_path(
    tmp_path: Path,
) -> None:
    first = tmp_path / "app.scip"
    second = tmp_path / "test.scip"
    first.write_bytes(_index_with_docs(["packages/app/src/shared.ts"], ["from-app"]))
    second.write_bytes(_index_with_docs(["packages/app/src/shared.ts"], ["from-test"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [first, second],
        out,
        projects=["packages/app/tsconfig.app.json", "packages/app/tsconfig.test.json"],
    )
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    assert [d.relative_path for d in merged.documents] == ["packages/app/src/shared.ts"]
    assert merged.documents[0].text == "from-test"


def test_merge_drops_unowned_references_when_the_owner_is_absent(tmp_path: Path) -> None:
    """A subset rebuild must not keep documents from a package that was not indexed."""
    dependent = tmp_path / "app.scip"
    dependent.write_bytes(
        _index_with_docs(
            ["packages/app/src/a.ts", "packages/lib/src/b.ts"],
            ["from-app", "from-app-ref"],
        )
    )
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([dependent], out, projects=["packages/app"])
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"packages/app/src/a.ts": "from-app"}


def test_merge_keeps_documents_from_a_root_level_tsconfig(tmp_path: Path) -> None:
    """A root tsconfig.app.json must not have its documents dropped as unowned."""
    app = tmp_path / "app.scip"
    app.write_bytes(_index_with_docs(["src/main.ts"], ["from-app"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([app], out, projects=["tsconfig.app.json"])
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"src/main.ts": "from-app"}


def test_merge_prefers_a_nested_member_over_a_root_tsconfig(tmp_path: Path) -> None:
    root = tmp_path / "root.scip"
    app = tmp_path / "app.scip"
    root.write_bytes(
        _index_with_docs(
            ["src/main.ts", "packages/app/src/a.ts"],
            ["from-root", "from-root-ref"],
        )
    )
    app.write_bytes(_index_with_docs(["packages/app/src/a.ts"], ["from-app"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [root, app],
        out,
        projects=["tsconfig.app.json", "packages/app"],
    )
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"src/main.ts": "from-root", "packages/app/src/a.ts": "from-app"}


def test_merge_drops_followed_docs_from_a_root_tsconfig_when_the_member_is_absent(
    tmp_path: Path,
) -> None:
    """A subset rebuild of tsconfig.app.json must not keep packages/app rows."""
    root = tmp_path / "root.scip"
    root.write_bytes(
        _index_with_docs(
            ["src/main.ts", "packages/app/src/a.ts"],
            ["from-root", "from-root-ref"],
        )
    )
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [root],
        out,
        projects=["tsconfig.app.json"],
        known_projects=["tsconfig.app.json", "packages/app"],
    )
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"src/main.ts": "from-root"}


def test_merge_keeps_docs_when_project_is_a_generated_tsconfig_scip_json(
    tmp_path: Path,
) -> None:
    """A member named dir/tsconfig.scip.json must match known-project dir."""
    app = tmp_path / "app.scip"
    app.write_bytes(_index_with_docs(["packages/app/src/a.ts"], ["from-app"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [app],
        out,
        projects=["packages/app/tsconfig.scip.json"],
        known_projects=["packages/app"],
    )
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"packages/app/src/a.ts": "from-app"}


def test_merge_drops_root_docs_when_sibling_app_configs_share_the_owner_scope(
    tmp_path: Path,
) -> None:
    """A root index merged last must not replace docs from a more specific dir."""
    app = tmp_path / "app.scip"
    test = tmp_path / "test.scip"
    root = tmp_path / "root.scip"
    app.write_bytes(_index_with_docs(["packages/app/src/a.ts"], ["from-app"]))
    test.write_bytes(_index_with_docs(["packages/app/src/a.spec.ts"], ["from-test"]))
    root.write_bytes(
        _index_with_docs(
            ["src/main.ts", "packages/app/src/a.ts"],
            ["from-root", "from-root-ref"],
        )
    )
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [app, test, root],
        out,
        projects=[
            "packages/app/tsconfig.app.json",
            "packages/app/tsconfig.test.json",
            "tsconfig.app.json",
        ],
    )
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {
        "packages/app/src/a.ts": "from-app",
        "packages/app/src/a.spec.ts": "from-test",
        "src/main.ts": "from-root",
    }


def test_merge_prefers_a_one_character_member_over_a_root_tsconfig(tmp_path: Path) -> None:
    """A root scope '.' must not tie a one-character member directory."""
    root = tmp_path / "root.scip"
    member = tmp_path / "a.scip"
    root.write_bytes(
        _index_with_docs(
            ["src/main.ts", "a/src/a.ts"],
            ["from-root", "from-root-ref"],
        )
    )
    member.write_bytes(_index_with_docs(["a/src/a.ts"], ["from-a"]))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [root, member],
        out,
        projects=["tsconfig.app.json", "a"],
        known_projects=["tsconfig.app.json", "a"],
    )
    scip_pb2 = _scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"src/main.ts": "from-root", "a/src/a.ts": "from-a"}


def test_a_failed_member_owns_the_paths_the_merge_would_take_from_it() -> None:
    """A nested member that indexed keeps its own paths; a generated target names
    its directory's scope."""
    known = ["src", "src/infra", "pkg", "tsconfig.repo.json"]
    paths = ["src/main.ts", "src/infra/net.ts", "pkg/a.ts", "eslint.config.mjs", "x/y.ts"]
    assert _MOD.owned_by(paths, ["src"], known) == ["src/main.ts"]
    assert _MOD.owned_by(paths, ["pkg/tsconfig.scip.json"], known) == ["pkg/a.ts"]
    assert _MOD.owned_by(paths, ["tsconfig.repo.json"], known) == ["eslint.config.mjs", "x/y.ts"]


def _failed_paths(tmp_path: Path, indexed: str, failed: str, docs: list[str]) -> list[str]:
    """Root `tsconfig.app.json` and `tsconfig.node.json`, one indexed, one failed."""
    part = tmp_path / "part.scip"
    part.write_bytes(_index_with_docs(docs))
    candidates = tmp_path / "candidates.txt"
    # NUL-separated, as `git ls-files -z` writes it.
    candidates.write_bytes(b"src/main.ts\0src/App.tsx\0vite.config.ts\0")
    out = tmp_path / "failed.txt"
    args = ["--output", str(tmp_path / "merged.scip"), "--project", indexed]
    args += ["--known-project", "tsconfig.app.json", "--known-project", "tsconfig.node.json"]
    args += ["--failed-project", failed, "--paths", str(candidates), "--failed-paths", str(out)]
    assert _MOD.main([*args, str(part)]) == 0
    return [part for part in out.read_bytes().decode("utf-8").split("\0") if part]


def test_a_failing_sibling_tsconfig_fails_only_the_files_no_sibling_indexed(
    tmp_path: Path,
) -> None:
    """Sibling tsconfigs share the scope '.': a file is failed only when the failed
    sibling is among its owners and no sibling that indexed holds its document."""
    app_failed = _failed_paths(
        tmp_path, "tsconfig.node.json", "tsconfig.app.json", ["vite.config.ts"]
    )
    assert app_failed == ["src/main.ts", "src/App.tsx"]
    node_failed = _failed_paths(
        tmp_path, "tsconfig.app.json", "tsconfig.node.json", ["src/main.ts", "src/App.tsx"]
    )
    assert node_failed == ["vite.config.ts"]


def test_a_failed_path_with_a_tab_in_its_name_is_written_back_intact(
    tmp_path: Path,
) -> None:
    """A candidate list is NUL-separated, so a name holding a tab rides it as the one
    path it is instead of a C-quoted line naming nothing; the failed list comes back
    NUL-separated too, and the converter reads that name as skipped."""
    part = tmp_path / "part.scip"
    part.write_bytes(_index_with_docs(["vite.config.ts"]))
    candidates = tmp_path / "candidates.txt"
    candidates.write_bytes(b"src/main.ts\0src/a\tb.ts\0vite.config.ts\0")
    out = tmp_path / "failed.txt"
    args = ["--output", str(tmp_path / "merged.scip"), "--project", "tsconfig.node.json"]
    args += ["--known-project", "tsconfig.app.json", "--known-project", "tsconfig.node.json"]
    args += ["--failed-project", "tsconfig.app.json", "--paths", str(candidates)]
    args += ["--failed-paths", str(out)]
    assert _MOD.main([*args, str(part)]) == 0
    assert [p for p in out.read_bytes().decode("utf-8").split("\0") if p] == [
        "src/main.ts",
        "src/a\tb.ts",
    ]


def test_a_path_a_sibling_indexed_is_not_failed_in_any_spelling(tmp_path: Path) -> None:
    """A path is one key: its raw bytes, on the merge's side and the candidate list's. A
    sibling indexed `src/caf<0xff>.ts`, whose name is not UTF-8; the failed sibling does
    not list it. Three paths nobody indexed stay failed: one that differs by another
    malformed byte, one holding a literal U+FFFD (both decode, under `replace`, to the
    indexed path's text), and a plain one."""
    part = tmp_path / "part.scip"
    part.write_bytes(_record(2, _record(1, b"src/caf\xff.ts")))
    candidates = tmp_path / "candidates.txt"
    candidates.write_bytes(
        b"src/caf\xff.ts\0src/caf\xfe.ts\0" + "src/caf\ufffd.ts".encode() + b"\0src/main.ts\0"
    )
    out = tmp_path / "failed.txt"
    args = ["--output", str(tmp_path / "merged.scip"), "--project", "tsconfig.node.json"]
    args += ["--known-project", "tsconfig.app.json", "--known-project", "tsconfig.node.json"]
    args += ["--failed-project", "tsconfig.app.json", "--paths", str(candidates)]
    args += ["--failed-paths", str(out)]
    assert _MOD.main([*args, str(part)]) == 0
    assert [p for p in out.read_bytes().split(b"\0") if p] == [
        b"src/caf\xfe.ts",
        "src/caf\ufffd.ts".encode(),
        b"src/main.ts",
    ]


def test_merge_copies_a_document_whose_strings_are_not_utf8(tmp_path: Path) -> None:
    """scip-typescript can write a string that is not UTF-8. The merge copies
    the document as it is and leaves the decision to the converter."""
    part = tmp_path / "app.scip"
    raw = _index_with_docs(
        ["packages/app/src/a.ts", "packages/app/src/bad.ts", "packages/lib/src/b.ts"],
        ["from-app", "ZZBADUTF8ZZ", "from-app-ref"],
    )
    part.write_bytes(raw.replace(b"ZZBADUTF8ZZ", b"\xff\xfeBADUTF8ZZ"))
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        [part],
        out,
        projects=["packages/app"],
        known_projects=["packages/app", "packages/lib"],
    )
    data = out.read_bytes()
    assert b"\xff\xfeBADUTF8ZZ" in data
    merged = _scip_pb2().Index()
    merged.ParseFromString(data.replace(b"\xff\xfeBADUTF8ZZ", b"ZZBADUTF8ZZ"))
    assert merged.metadata.project_root == "file:///repo"
    docs = {d.relative_path: d.text for d in merged.documents}
    assert docs == {"packages/app/src/a.ts": "from-app", "packages/app/src/bad.ts": "ZZBADUTF8ZZ"}


def test_merge_keeps_every_parts_external_symbols(tmp_path: Path) -> None:
    scip_pb2 = _scip_pb2()
    parts = []
    for name in ("lodash", "react"):
        idx = scip_pb2.Index()
        idx.metadata.project_root = "file:///repo"
        idx.external_symbols.add().symbol = f"scip-typescript npm {name} 1.0.0 `index.d.ts`/"
        part = tmp_path / f"{name}.scip"
        part.write_bytes(idx.SerializeToString())
        parts.append(part)
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(parts, out)
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    assert [s.symbol for s in merged.external_symbols] == [
        "scip-typescript npm lodash 1.0.0 `index.d.ts`/",
        "scip-typescript npm react 1.0.0 `index.d.ts`/",
    ]


def test_merge_may_write_over_one_of_its_inputs(tmp_path: Path) -> None:
    a = tmp_path / "a.scip"
    b = tmp_path / "b.scip"
    a.write_bytes(_index_with_docs(["packages/app/src/a.ts"]))
    b.write_bytes(_index_with_docs(["packages/lib/src/b.ts"]))
    _MOD.merge_indexes([a, b], a)
    merged = _scip_pb2().Index()
    merged.ParseFromString(a.read_bytes())
    assert [d.relative_path for d in merged.documents] == [
        "packages/app/src/a.ts",
        "packages/lib/src/b.ts",
    ]
    assert not (tmp_path / "a.scip.tmp").exists()


def _last_record_header(raw: bytes) -> tuple[int, int]:
    """The offset of the last document's length byte and that length. The index
    ends with the document, whose length is below 128."""
    last = _scip_pb2().Index.FromString(raw).documents[-1].SerializeToString()
    at = len(raw) - len(last) - 1
    assert raw[at] == len(last) < 0x80
    return at, len(last)


def _damaged(raw: bytes, how: str) -> bytes:
    at, length = _last_record_header(raw)
    if how == "length one byte too long":
        return raw[:at] + bytes([length + 1]) + raw[at + 1 :]
    if how == "last byte cut off":
        return raw[:-1]
    return raw[:at]  # ends right after the record's tag


@pytest.mark.parametrize(
    "how", ["length one byte too long", "last byte cut off", "ends inside the record header"]
)
def test_merge_rejects_a_part_whose_record_runs_past_its_end(tmp_path: Path, how: str) -> None:
    """The old merge parsed the whole index and refused such a part. Copying the
    record with a fresh header would turn the corruption into a valid document."""
    good = tmp_path / "good.scip"
    broken = tmp_path / "broken.scip"
    good.write_bytes(_index_with_docs(["packages/lib/src/b.ts"], ["from-lib"]))
    raw = _index_with_docs(["packages/app/src/a.ts", "packages/app/src/c.ts"], ["a", "c"])
    broken.write_bytes(_damaged(raw, how))
    out = tmp_path / "merged.scip"
    with pytest.raises(SystemExit, match=r"broken\.scip: corrupt part"):
        _MOD.merge_indexes([good, broken], out)
    assert not out.exists()
    assert not (tmp_path / "merged.scip.tmp").exists()


def test_the_reader_names_the_offset_of_a_record_that_runs_past_the_end() -> None:
    raw = _index_with_docs(["packages/app/src/a.ts"], ["a"])
    at, _ = _last_record_header(raw)
    grown = _damaged(raw, "length one byte too long")
    with pytest.raises(ValueError, match=rf"record at {at + 1} runs 1 bytes past the end"):
        list(_MOD._top_level_records(grown))


# Bytes after a valid index that the protobuf parser refuses. Each is a field 9
# (tag byte 0x48 | wire type) unless the case is about the tag itself.
_REFUSED_TAILS = {
    "fixed32 with one payload byte": bytes([0x4D, 0x01]),
    "fixed32 with no payload": bytes([0x4D]),
    "fixed64 with seven payload bytes": bytes([0x49]) + bytes(7),
    "fixed64 with no payload": bytes([0x49]),
    "varint that runs off the end": bytes([0x48, 0x80]),
    "varint with no byte": bytes([0x48]),
    "varint longer than ten bytes": bytes([0x48]) + bytes([0x80] * 10) + bytes([0x00]),
    "tag that runs off the end": bytes([0x80]),
    "field number 0": bytes([0x00, 0x01]),
    "group that is never closed": bytes([0x4B, 0x08, 0x01]),
    "group closed by another field": bytes([0x4B, 0x54]),
    "end group with no start": bytes([0x4C]),
    "wire type 6": bytes([0x4E]),
    "wire type 7": bytes([0x4F]),
    "unknown record with a long length": bytes([0x4A, 0x05, 0x01]),
}


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        low, n = n & 0x7F, n >> 7
        out.append(low | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint(field << 3 | wire)


_MAX_FIELD = (1 << 29) - 1

# More bytes the protobuf parser refuses: field numbers outside 1..2**29 - 1 (also in
# group tags), tags and lengths longer than five bytes or beyond 32 bits, huge lengths.
_REFUSED_TAILS.update(
    {
        "field number 2**29": _tag(_MAX_FIELD + 1, 2) + b"\x00",
        "field number 2**29 on a varint": _tag(_MAX_FIELD + 1, 0) + b"\x01",
        "field number 2**32": _tag(1 << 32, 2) + b"\x00",
        "group with field number 2**29": _tag(_MAX_FIELD + 1, 3) + _tag(_MAX_FIELD + 1, 4),
        "group holding field number 2**29": (
            _tag(9, 3) + _tag(_MAX_FIELD + 1, 0) + b"\x01" + _tag(9, 4)
        ),
        "tag of six bytes": b"\xc8\x80\x80\x80\x80\x00\x01",
        "tag of ten bytes": b"\xc8" + b"\x80" * 8 + b"\x00\x01",
        "tag of five bytes beyond 32 bits": b"\xc8\xff\xff\xff\x1f\x01",
        "length of six bytes": _tag(9, 2) + b"\x80" * 5 + b"\x00",
        "length of ten bytes": _tag(9, 2) + b"\x80" * 9 + b"\x00",
        "length of five bytes beyond 32 bits": _tag(9, 2) + b"\x80\x80\x80\x80\x10",
        "length 2**63": _tag(9, 2) + _varint(1 << 63),
        "length 2**64 - 1": _tag(9, 2) + _varint((1 << 64) - 1),
        "group tag of six bytes inside a group": (
            _tag(9, 3) + b"\xc8\x80\x80\x80\x80\x00\x01" + _tag(9, 4)
        ),
    }
)

# Bytes the parser accepts and skips: the reserved range 19000..19999, the largest
# field number, and redundant trailing zero bytes within five bytes.
_ACCEPTED_TAILS = {
    "largest field number": _tag(_MAX_FIELD, 2) + b"\x00",
    "largest field number on a varint": _tag(_MAX_FIELD, 0) + b"\x01",
    "group with the largest field number": _tag(_MAX_FIELD, 3) + _tag(_MAX_FIELD, 4),
    "reserved field 19000": _tag(19000, 2) + b"\x00",
    "reserved field 19999 on a varint": _tag(19999, 0) + b"\x01",
    "group holding a reserved field": _tag(9, 3) + _tag(19500, 0) + b"\x01" + _tag(9, 4),
    "tag with one redundant zero byte": b"\xc8\x00\x01",
    "tag padded to five bytes": b"\xc8\x80\x80\x80\x00\x01",
    "end group tag padded": _tag(9, 3) + b"\xcc\x00",
    "length padded to five bytes": _tag(9, 2) + b"\x81\x80\x80\x80\x00" + b"x",
    "length with one redundant zero byte": _tag(9, 2) + b"\x81\x00" + b"x",
}

# A value varint of ten bytes is accepted whatever its tenth byte holds (upb and the
# pure-Python backend agree); an eleventh byte is refused above.
for _last in (0x00, 0x01, 0x02, 0x7F):
    _ten = b"\xff" * 9 + bytes([_last])
    _ACCEPTED_TAILS[f"value varint of ten bytes ending 0x{_last:02x}"] = _tag(9, 0) + _ten
    _ACCEPTED_TAILS[f"group value varint of ten bytes ending 0x{_last:02x}"] = (
        _tag(9, 3) + _tag(9, 0) + _ten + _tag(9, 4)
    )


_REFUSED = pytest.mark.parametrize("how", list(_REFUSED_TAILS))


def _refused_part(how: str) -> bytes:
    raw = _index_with_docs(["packages/app/src/a.ts"], ["a"]) + _REFUSED_TAILS[how]
    with pytest.raises(DecodeError):
        _scip_pb2().Index.FromString(raw)  # the case is one the parser refuses
    return raw


@_REFUSED
def test_the_reader_refuses_what_the_protobuf_parser_refuses(how: str) -> None:
    with pytest.raises(ValueError):
        list(_MOD._top_level_records(_refused_part(how)))


@_REFUSED
def test_merge_rejects_a_part_the_protobuf_parser_rejects(tmp_path: Path, how: str) -> None:
    """A fixed-width value, varint or group cut short is as corrupt as a cut record."""
    good = tmp_path / "good.scip"
    broken = tmp_path / "broken.scip"
    good.write_bytes(_index_with_docs(["packages/lib/src/b.ts"], ["from-lib"]))
    broken.write_bytes(_refused_part(how))
    out = tmp_path / "merged.scip"
    with pytest.raises(SystemExit, match=r"broken\.scip: corrupt part"):
        _MOD.merge_indexes([good, broken], out)
    assert not out.exists()
    assert not (tmp_path / "merged.scip.tmp").exists()


def test_merge_accepts_a_part_with_a_balanced_unknown_group(tmp_path: Path) -> None:
    """The parser skips a closed group in a field it does not know, nested or not."""
    part = tmp_path / "grouped.scip"
    part.write_bytes(
        _index_with_docs(["packages/app/src/a.ts"], ["a"]) + bytes([0x4B, 0x53, 0x54, 0x4C])
    )
    _scip_pb2().Index.FromString(part.read_bytes())
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([part], out)
    merged = _scip_pb2().Index.FromString(out.read_bytes())
    assert [d.relative_path for d in merged.documents] == ["packages/app/src/a.ts"]


@pytest.mark.parametrize("how", list(_ACCEPTED_TAILS))
def test_the_reader_accepts_what_the_protobuf_parser_accepts(how: str) -> None:
    raw = _index_with_docs(["packages/app/src/a.ts"], ["a"]) + _ACCEPTED_TAILS[how]
    _scip_pb2().Index.FromString(raw)  # the case is one the parser accepts
    assert [f for f, _ in _MOD._top_level_records(raw)][:2] == [1, 2]


@pytest.mark.parametrize("how", list(_ACCEPTED_TAILS))
def test_merge_keeps_a_part_the_protobuf_parser_accepts(tmp_path: Path, how: str) -> None:
    part = tmp_path / "part.scip"
    part.write_bytes(_index_with_docs(["packages/app/src/a.ts"], ["a"]) + _ACCEPTED_TAILS[how])
    _scip_pb2().Index.FromString(part.read_bytes())
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([part], out)
    merged = _scip_pb2().Index.FromString(out.read_bytes())
    assert [d.relative_path for d in merged.documents] == ["packages/app/src/a.ts"]


def _record(field: int, payload: bytes, wire: int = 2) -> bytes:
    return _tag(field, wire) + (_varint(len(payload)) if wire == 2 else b"") + payload


def _path_record(*paths: str) -> bytes:
    """One document record whose relative_path (field 1) is written once per path."""
    return _record(2, b"".join(_record(1, p.encode()) for p in paths))


_REPEATED_PATH_DOCS = {
    "two paths then the first again": [("pkg/first.ts", "pkg/second.ts"), ("pkg/first.ts",)],
    "two paths, the second alone": [("pkg/first.ts", "pkg/second.ts"), ("pkg/second.ts",)],
    "three paths": [("a.ts", "b.ts", "c.ts")],
}


@pytest.mark.parametrize("how", list(_REPEATED_PATH_DOCS))
def test_merge_keys_a_document_by_the_last_relative_path_the_parser_keeps(
    tmp_path: Path, how: str
) -> None:
    """A singular field written twice takes its last value, as the parser takes it."""
    raw = b"".join(_path_record(*paths) for paths in _REPEATED_PATH_DOCS[how])
    parsed = _scip_pb2().Index.FromString(raw)
    part = tmp_path / "part.scip"
    part.write_bytes(raw)
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([part], out)
    merged = _scip_pb2().Index.FromString(out.read_bytes())
    expected = {d.relative_path: d for d in parsed.documents}  # last copy of a path wins
    assert {d.relative_path for d in merged.documents} == set(expected)
    assert len(merged.documents) == len(expected)


def test_merge_keeps_both_documents_of_the_reviewers_pair(tmp_path: Path) -> None:
    """One document carrying first.ts then second.ts is second.ts; a separate
    first.ts is another file. The merge keeps both."""
    raw = _path_record("pkg/first.ts", "pkg/second.ts") + _path_record("pkg/first.ts")
    assert [d.relative_path for d in _scip_pb2().Index.FromString(raw).documents] == [
        "pkg/second.ts",
        "pkg/first.ts",
    ]
    part = tmp_path / "part.scip"
    part.write_bytes(raw)
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([part], out)
    merged = _scip_pb2().Index.FromString(out.read_bytes())
    assert [d.relative_path for d in merged.documents] == ["pkg/second.ts", "pkg/first.ts"]


@pytest.mark.parametrize("reverse", [False, True], ids=["malformed first", "literal first"])
@pytest.mark.parametrize("projects", [None, ["pkg"]], ids=["no project", "owned by pkg"])
def test_merge_keeps_paths_that_differ_only_by_a_malformed_byte(
    tmp_path: Path, reverse: bool, projects: list[str] | None
) -> None:
    """A path with a stray 0xff byte decodes to the same text as one with a
    literal U+FFFD. They are two documents; the merge keeps both, in either
    input order. Ownership still reads the decoded text, which is the same
    for both."""
    malformed = _record(2, _record(1, b"pkg/a\xff.ts"))
    literal = _record(2, _record(1, "pkg/a\ufffd.ts".encode()))
    inputs = [literal, malformed] if reverse else [malformed, literal]
    parts = []
    for i, raw in enumerate(inputs):
        part = tmp_path / f"part{i}.scip"
        part.write_bytes(raw)
        parts.append(part)
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(
        parts,
        out,
        projects=None if projects is None else projects * len(parts),
        known_projects=projects,
    )
    kept = [bytes(p) for field, p in _MOD._top_level_records(out.read_bytes()) if field == 2]
    assert kept == [raw[2:] for raw in inputs]  # a two-byte record header, then the payload


_DOCUMENT_PATH_PAYLOADS = {
    "no path": b"",
    "one path": _record(1, b"a.ts"),
    "last of two": _record(1, b"a.ts") + _record(1, b"b.ts"),
    "last of three around another field": (
        _record(1, b"a.ts") + _record(5, b"text") + _record(1, b"b.ts") + _record(1, b"c.ts")
    ),
    "an empty last path": _record(1, b"a.ts") + _record(1, b""),
    "a varint on field 1 is not the path": _record(1, b"a.ts") + _record(1, b"\x05", wire=0),
    "a varint on field 1 alone": _record(1, b"\x05", wire=0),
}


@pytest.mark.parametrize("how", list(_DOCUMENT_PATH_PAYLOADS))
def test_document_path_is_what_the_protobuf_parser_reads(how: str) -> None:
    payload = _DOCUMENT_PATH_PAYLOADS[how]
    doc = _scip_pb2().Document.FromString(payload)
    assert _MOD._converter._document_path_bytes(payload) == doc.relative_path.encode()


_REPEATED_METADATA = {
    "project_root twice": _record(1, _record(3, b"file:///a"))
    + _record(1, _record(3, b"file:///b")),
    "the later record sets other fields": (
        _record(1, _record(3, b"file:///a")) + _record(1, _record(1, b"\x01", wire=0))
    ),
    "tool info then project_root": (
        _record(1, _record(2, _record(1, b"scip-typescript")))
        + _record(1, _record(3, b"file:///c"))
    ),
}


@pytest.mark.parametrize("how", list(_REPEATED_METADATA))
def test_the_converter_and_merge_read_repeated_metadata_as_the_parser_does(
    tmp_path: Path, how: str
) -> None:
    raw = _REPEATED_METADATA[how] + _path_record("a.ts")
    parsed = _scip_pb2().Index.FromString(raw)
    root = parsed.metadata.project_root
    assert _MOD._converter._project_root(raw, _scip_pb2()) == (
        Path(root.removeprefix("file://")) if root else None
    )
    part = tmp_path / "part.scip"
    part.write_bytes(raw)
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([part], out)
    assert _scip_pb2().Index.FromString(out.read_bytes()).metadata == parsed.metadata


def test_merge_returns_the_kept_paths_as_raw_bytes(tmp_path: Path) -> None:
    """The merge keys its documents on raw bytes and returns that key, so a caller
    compares a path in one spelling: a stray 0xff byte stays 0xff."""
    plain = tmp_path / "plain.scip"
    plain.write_bytes(_index_with_docs(["pkg/a.ts"]))
    odd = tmp_path / "odd.scip"
    odd.write_bytes(_record(2, _record(1, b"pkg/b\xff.ts")))
    out = tmp_path / "merged.scip"
    kept = _MOD.merge_indexes([plain, odd], out)
    assert kept == {b"pkg/a.ts", b"pkg/b\xff.ts"}


def test_merge_does_not_truncate_an_input_named_like_the_temporary(tmp_path: Path) -> None:
    first = tmp_path / "result.scip.tmp"
    second = tmp_path / "second.scip"
    first.write_bytes(_index_with_docs(["packages/app/src/a.ts"]))
    second.write_bytes(_index_with_docs(["packages/lib/src/b.ts"]))
    before = first.read_bytes()
    out = tmp_path / "result.scip"
    _MOD.merge_indexes([first, second], out)
    assert first.read_bytes() == before
    merged = _scip_pb2().Index()
    merged.ParseFromString(out.read_bytes())
    assert [d.relative_path for d in merged.documents] == [
        "packages/app/src/a.ts",
        "packages/lib/src/b.ts",
    ]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "result.scip",
        "result.scip.tmp",
        "second.scip",
    ]


def test_merge_dedupes_external_symbols_on_the_raw_payload(tmp_path: Path) -> None:
    """Every member's part names the same external package; the merged index
    keeps one copy of each, the way documents are keyed on their raw path."""
    scip_pb2 = _scip_pb2()
    parts = []
    for own in ("lodash", "react"):
        idx = scip_pb2.Index()
        idx.metadata.project_root = "file:///repo"
        shared = idx.external_symbols.add()
        shared.symbol = "scip-typescript npm lodash 1.0.0 `index.d.ts`/"
        other = idx.external_symbols.add()
        other.symbol = f"scip-typescript npm {own} 1.0.0 `index.d.ts`/"
        part = tmp_path / f"{own}.scip"
        part.write_bytes(idx.SerializeToString())
        parts.append(part)
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes(parts, out)
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    assert [s.symbol for s in merged.external_symbols] == [
        "scip-typescript npm lodash 1.0.0 `index.d.ts`/",
        "scip-typescript npm react 1.0.0 `index.d.ts`/",
    ]


def test_merge_keys_external_symbols_on_the_payload_bytes(tmp_path: Path, monkeypatch) -> None:
    """A part's payload is a memoryview slice of the mmap, and only a read-only
    byte view is hashable: the same slice of a *writable* mapping raises in
    `setdefault` before the merge can write the index. The key is the payload
    bytes, so a part read through a writable mapping merges the way one read
    read-only does — the dedupe cannot ride on a property of the buffer."""
    import mmap as _mmap
    import os as _os

    scip_pb2 = _scip_pb2()
    idx = scip_pb2.Index()
    idx.metadata.project_root = "file:///repo"
    for name in ("lodash", "react"):
        idx.external_symbols.add().symbol = f"scip-typescript npm {name} 1.0.0 `index.d.ts`/"
    part = tmp_path / "part.scip"
    part.write_bytes(idx.SerializeToString())
    out = tmp_path / "merged.scip"

    def _writable_mapping(index_path: str):
        """The part as a memoryview over a read-write mmap of the same file."""
        with open(index_path, "r+b") as fh:
            if _os.fstat(fh.fileno()).st_size == 0:
                return b""
            return memoryview(_mmap.mmap(fh.fileno(), 0))

    monkeypatch.setattr(_MOD, "_read_index", _writable_mapping)
    _MOD.merge_indexes([part, part], out)
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    assert [s.symbol for s in merged.external_symbols] == [
        "scip-typescript npm lodash 1.0.0 `index.d.ts`/",
        "scip-typescript npm react 1.0.0 `index.d.ts`/",
    ]
