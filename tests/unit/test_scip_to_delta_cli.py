"""scip_to_delta.py's command line over real, tiny SCIP indexes built with the vendored
bindings: a full conversion, an incremental window, a rename, a delete, an empty
window, a module below the repository root, and the exit codes the harness relies on.
The workers read the `--dry-run` file, so these tests pin its shape."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
from google.protobuf.message import DecodeError

_HARNESS = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness"
_CONVERTER = _HARNESS / "scip_to_delta.py"


def _pb():
    spec = importlib.util.spec_from_file_location("scip_pb2", _HARNESS / "vendor" / "scip_pb2.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("scip_pb2", mod)
    spec.loader.exec_module(mod)
    return sys.modules["scip_pb2"]


def _fn(name: str, disamb: str) -> str:
    return f"scip-clang cxx . . DB/{name}({disamb})."


def _add_doc(index, path: str, defs: list[tuple[str, int]], refs: list[tuple[str, int]]) -> None:
    """One document: a definition occurrence per (symbol, 0-based line), a reference
    occurrence per (symbol, 0-based line)."""
    pb = _pb()
    doc = index.documents.add()
    doc.relative_path = path
    for symbol, line in defs:
        occ = doc.occurrences.add()
        occ.symbol = symbol
        occ.symbol_roles = pb.SymbolRole.Definition
        occ.range.extend([line, 5, 6])
    for symbol, line in refs:
        occ = doc.occurrences.add()
        occ.symbol = symbol
        occ.range.extend([line, 4, 5])


def _index(tmp_path: Path, name: str = "index.scip") -> Path:
    """a.cpp defines f and g, g calls f; b.cpp defines h, which calls f."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///nonexistent-checkout"
    _add_doc(index, "src/b.cpp", [(_fn("h", "cc"), 0)], [(_fn("f", "aa"), 1)])
    _add_doc(index, "src/a.cpp", [(_fn("f", "aa"), 0), (_fn("g", "bb"), 2)], [(_fn("f", "aa"), 3)])
    out = tmp_path / name
    out.write_bytes(index.SerializeToString())
    return out


def _lines(tmp_path: Path, name: str, paths: list[str]) -> Path:
    """A window list as `git_paths` writes it: NUL-separated raw names."""
    p = tmp_path / name
    p.write_bytes(b"".join(x.encode() + b"\0" for x in paths))
    return p


def _convert(tmp_path: Path, index: Path, *extra: str) -> tuple[dict, str]:
    out = tmp_path / "delta.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(_CONVERTER),
            "--index",
            str(index),
            "--commit",
            "h" * 40,
            "--source-root",
            "",
            *extra,
            "--dry-run",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(out.read_text()), proc.stdout


def _names(delta: dict) -> dict[str, list[str]]:
    return {f["path"]: [s["qualified_name"] for s in f["symbols"]] for f in delta["files"]}


def _calls(delta: dict) -> set[tuple[str, str, str, int]]:
    return {
        (f["path"], e["from_qualified_name"], e["to_qualified_name"], e["line"])
        for f in delta["files"]
        for e in f["edges"]
        if e["edge_kind"] == "calls"
    }


def test_a_full_conversion_carries_every_document(tmp_path: Path) -> None:
    delta, stdout = _convert(tmp_path, _index(tmp_path), "--full")
    assert delta["delta_version"] == 1 and delta["commit"] == "h" * 40 and delta["base"] == ""
    assert _names(delta) == {"src/a.cpp": ["DB::f", "DB::g"], "src/b.cpp": ["DB::h"]}
    assert _calls(delta) == {("src/a.cpp", "DB::g", "DB::f", 4), ("src/b.cpp", "DB::h", "DB::f", 2)}
    assert delta["deleted_files"] == []
    # without a source root there is no constructor claim for the namespace
    assert "features" not in delta
    assert all(not f["deleted"] for f in delta["files"])
    assert stdout.splitlines()[0].startswith("delta: 2 files, 3 symbols, 2 edges")


def test_an_incremental_window_carries_only_the_changed_documents(tmp_path: Path) -> None:
    changed = _lines(tmp_path, "changed.txt", ["src/b.cpp"])
    delta, _ = _convert(
        tmp_path, _index(tmp_path), "--base", "b" * 40, "--changed-files", str(changed)
    )
    assert delta["base"] == "b" * 40
    assert _names(delta) == {"src/b.cpp": ["DB::h"]}
    assert _calls(delta) == {("src/b.cpp", "DB::h", "DB::f", 2)}


def test_a_rename_is_the_new_document_plus_the_old_path_deleted(tmp_path: Path) -> None:
    changed = _lines(tmp_path, "changed.txt", ["src/a.cpp"])
    deleted = _lines(tmp_path, "deleted.txt", ["src/old_a.cpp"])
    delta, _ = _convert(
        tmp_path,
        _index(tmp_path),
        "--base",
        "b" * 40,
        "--changed-files",
        str(changed),
        "--deleted-files",
        str(deleted),
    )
    assert _names(delta) == {"src/a.cpp": ["DB::f", "DB::g"]}
    assert delta["deleted_files"] == ["src/old_a.cpp"]


def test_a_delete_only_window_tombstones_the_path(tmp_path: Path) -> None:
    changed = _lines(tmp_path, "changed.txt", [])
    deleted = _lines(tmp_path, "deleted.txt", ["src/gone.cpp", ""])
    delta, stdout = _convert(
        tmp_path,
        _index(tmp_path),
        "--base",
        "b" * 40,
        "--changed-files",
        str(changed),
        "--deleted-files",
        str(deleted),
    )
    assert delta["files"] == [] and delta["deleted_files"] == ["src/gone.cpp"]
    assert stdout.startswith("delta: 0 files, 0 symbols, 0 edges")


def test_an_empty_window_is_an_empty_delta(tmp_path: Path) -> None:
    changed = _lines(tmp_path, "changed.txt", [])
    delta, _ = _convert(
        tmp_path, _index(tmp_path), "--base", "b" * 40, "--changed-files", str(changed)
    )
    assert delta["files"] == [] and delta["deleted_files"] == []


def test_an_empty_index_is_an_empty_delta(tmp_path: Path) -> None:
    empty = tmp_path / "empty.scip"
    empty.write_bytes(b"")
    delta, _ = _convert(tmp_path, empty, "--full")
    assert delta["files"] == [] and delta["deleted_files"] == []


def test_a_module_below_the_root_gets_repository_relative_paths(tmp_path: Path) -> None:
    changed = _lines(tmp_path, "changed.txt", ["svc/src/a.cpp", "elsewhere/x.cpp"])
    deleted = _lines(tmp_path, "deleted.txt", ["svc/src/gone.cpp"])
    delta, _ = _convert(
        tmp_path,
        _index(tmp_path),
        "--path-prefix",
        "svc/",
        "--changed-files",
        str(changed),
        "--deleted-files",
        str(deleted),
    )
    assert list(_names(delta)) == ["svc/src/a.cpp"]
    assert delta["deleted_files"] == ["svc/src/gone.cpp"]


def test_upload_mode_without_a_url_or_token_exits_2(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(_CONVERTER),
            "--index",
            str(_index(tmp_path)),
            "--commit",
            "h" * 40,
            "--source-root",
            "",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2 and "--loom-url and --token required" in proc.stderr


@pytest.mark.parametrize("flag", ["--index", "--commit"])
def test_a_missing_required_argument_is_a_usage_error(tmp_path: Path, flag: str) -> None:
    args = {"--index": str(_index(tmp_path)), "--commit": "h" * 40}
    args.pop(flag)
    proc = subprocess.run(
        [sys.executable, str(_CONVERTER), *[x for kv in args.items() for x in kv]],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2 and flag in proc.stderr


def test_the_delta_is_sorted_by_path_whatever_order_the_indexer_wrote(tmp_path: Path) -> None:
    """A parallel indexer writes documents in completion order; the delta does not
    follow it. Two indexes that differ only in document order give the same bytes."""
    pb = _pb()
    shuffled = pb.Index()
    shuffled.ParseFromString(_index(tmp_path).read_bytes())
    docs = list(shuffled.documents)
    shuffled.ClearField("documents")
    shuffled.documents.extend(reversed(docs))
    other = tmp_path / "reversed.scip"
    other.write_bytes(shuffled.SerializeToString())
    deleted = _lines(tmp_path, "deleted.txt", ["src/z.cpp", "src/y.cpp", "src/z.cpp"])

    first, _ = _convert(tmp_path, _index(tmp_path), "--full", "--deleted-files", str(deleted))
    first_bytes = (tmp_path / "delta.json").read_bytes()
    second, _ = _convert(tmp_path, other, "--full", "--deleted-files", str(deleted))
    assert [f["path"] for f in first["files"]] == ["src/a.cpp", "src/b.cpp"]
    assert first["deleted_files"] == ["src/y.cpp", "src/z.cpp"]
    assert (tmp_path / "delta.json").read_bytes() == first_bytes
    assert second == first


def test_a_failed_conversion_leaves_no_delta_file(tmp_path: Path) -> None:
    """The workers read "no file" as "nothing changed in the window": a run that fails
    part-way must not leave a truncated delta behind."""
    broken = tmp_path / "broken.scip"
    broken.write_bytes(_index(tmp_path).read_bytes()[:-7])
    out = tmp_path / "delta.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(_CONVERTER),
            "--index",
            str(broken),
            "--commit",
            "h" * 40,
            "--source-root",
            "",
            "--full",
            "--dry-run",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["broken.scip", "index.scip"]


_FACTORY_SRC = (
    "void use() {\n  auto p = std::make_shared<Foo>(1);\n}\nstruct Foo {\n  Foo(int);\n};\n"
)


def _factory_index(tmp_path: Path, scheme: str) -> Path:
    """One document whose line 2 constructs Foo through `make_shared<Foo>`, and whose
    type Foo has a method named Foo — a constructor's shape in any scheme."""
    pb = _pb()
    head = {"cxx": "cxx . . $", "scip-python": "scip-python python pkg 0.1"}.get(
        scheme, f"{scheme} gomod example.com/m v1"
    )
    index = pb.Index()
    doc = index.documents.add()
    doc.relative_path = "src/a.cpp"
    col = _FACTORY_SRC.splitlines()[1].index("Foo")
    for symbol, rng, role in (
        (f"{head} DB/use(aa).", [0, 5, 8], pb.SymbolRole.Definition),
        (f"{head} std/make_shared(bb).", [1, 16, 27], 0),
        (f"{head} DB/Foo#", [1, col, col + 3], 0),
        (f"{head} DB/Foo#", [3, 7, 10], pb.SymbolRole.Definition),
        (f"{head} DB/Foo#Foo(cc).", [4, 2, 5], pb.SymbolRole.Definition),
    ):
        occ = doc.occurrences.add()
        occ.symbol, occ.symbol_roles = symbol, role
        occ.range.extend(rng)
    out = tmp_path / f"{scheme}.scip"
    out.write_bytes(index.SerializeToString())
    return out


@pytest.mark.parametrize(
    ("scheme", "claims"), [("cxx", True), ("scip-python", False), ("scip-go", False)]
)
def test_only_a_scip_clang_index_claims_constructor_calls(
    tmp_path: Path, scheme: str, claims: bool
) -> None:
    """`ctor_calls` says every constructor call through a C++ factory is in the delta.
    Only scip-clang indexes carry that form: another scheme computes no factory edge,
    even for a line shaped like one, and claims nothing for the namespace."""
    root = tmp_path / "checkout"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.cpp").write_text(_FACTORY_SRC)
    out = tmp_path / "delta.json"
    subprocess.run(
        [
            sys.executable,
            str(_CONVERTER),
            "--index",
            str(_factory_index(tmp_path, scheme)),
            "--commit",
            "h" * 40,
            "--full",
            "--source-root",
            str(root),
            "--dry-run",
            str(out),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    delta = json.loads(out.read_text())
    factory = [
        e
        for f in delta["files"]
        for e in f["edges"]
        if e["edge_kind"] == "calls" and e["to_qualified_name"].endswith("Foo::Foo")
    ]
    # another scheme's full run speaks for no constructor call either way
    assert delta.get("features") == (["ctor_calls", "full"] if claims else None)
    assert (delta["stats"]["factory_ctor_edges"] == 1) is claims
    assert bool(factory) is claims


def test_a_record_that_runs_past_the_end_of_the_index_fails_the_run(tmp_path: Path) -> None:
    """The reader used to cut such a record to the bytes left, so one more byte
    in a document's length made the run succeed on the document it had."""
    index = _index(tmp_path)
    raw = index.read_bytes()
    last = _pb().Index.FromString(raw).documents[-1].SerializeToString()
    at = len(raw) - len(last) - 1
    assert raw[at] == len(last) < 0x80
    index.write_bytes(raw[:at] + bytes([len(last) + 1]) + raw[at + 1 :])
    proc = subprocess.run(
        [sys.executable, str(_CONVERTER), "--index", str(index), "--commit", "h" * 40]
        + ["--source-root", "", "--dry-run", str(tmp_path / "delta.json")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "past the end" in proc.stderr
    assert not (tmp_path / "delta.json").exists()


# Bytes after a valid index that the protobuf parser refuses (field 9 unless the case
# is about the tag itself).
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


def _convert_raw(tmp_path: Path, raw: bytes) -> subprocess.CompletedProcess[str]:
    index = tmp_path / "damaged.scip"
    index.write_bytes(raw)
    return subprocess.run(
        [sys.executable, str(_CONVERTER), "--index", str(index), "--commit", "h" * 40]
        + ["--source-root", "", "--dry-run", str(tmp_path / "delta.json")],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("how", list(_REFUSED_TAILS))
def test_the_converter_refuses_what_the_protobuf_parser_refuses(tmp_path: Path, how: str) -> None:
    """A fixed-width value, varint, tag or group cut short used to be skipped, so
    the run converted the records before it and exited 0."""
    raw = _index(tmp_path).read_bytes() + _REFUSED_TAILS[how]
    with pytest.raises(DecodeError):
        _pb().Index.FromString(raw)  # the case is one the parser refuses
    proc = _convert_raw(tmp_path, raw)
    assert proc.returncode != 0
    assert "ValueError" in proc.stderr
    assert not (tmp_path / "delta.json").exists()


def test_the_converter_skips_a_balanced_unknown_group(tmp_path: Path) -> None:
    raw = _index(tmp_path).read_bytes() + bytes([0x4B, 0x53, 0x54, 0x4C])
    _pb().Index.FromString(raw)
    proc = _convert_raw(tmp_path, raw)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("how", list(_ACCEPTED_TAILS))
def test_the_converter_accepts_what_the_protobuf_parser_accepts(tmp_path: Path, how: str) -> None:
    raw = _index(tmp_path).read_bytes() + _ACCEPTED_TAILS[how]
    _pb().Index.FromString(raw)
    proc = _convert_raw(tmp_path, raw)
    assert proc.returncode == 0, proc.stderr


def _converter():
    spec = importlib.util.spec_from_file_location("scip_to_delta_utf8", _CONVERTER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# The three bytes a lone surrogate encodes to, which a JavaScript string can hold.
_SURROGATE = b"\xed\xa0\x80"


def test_documentation_that_is_not_utf8_is_read_and_the_rest_converted(tmp_path: Path) -> None:
    pb = _pb()
    index = pb.Index.FromString(_index(tmp_path).read_bytes())
    info = index.documents[1].symbols.add()
    info.symbol = _fn("f", "aa")
    info.documentation.append("note-ZZZ")
    raw = index.SerializeToString().replace(b"note-ZZZ", b"note-" + _SURROGATE)
    with pytest.raises(DecodeError):
        pb.Index.FromString(raw)
    proc = _convert_raw(tmp_path, raw)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr.count("src/a.cpp: read text that is not UTF-8") == 1
    delta = json.loads((tmp_path / "delta.json").read_text())
    assert _names(delta) == {"src/a.cpp": ["DB::f", "DB::g"], "src/b.cpp": ["DB::h"]}
    (f,) = (x for f in delta["files"] for x in f["symbols"] if x["qualified_name"] == "DB::f")
    assert f["doc"] == "note-???"


def test_a_symbol_that_is_not_utf8_skips_its_document(tmp_path: Path) -> None:
    # a `?` in a name could make it another symbol's, so a name is never rewritten: the
    # document that holds it is skipped (named, marked), and the rest of the index converts
    raw = _index(tmp_path).read_bytes().replace(b"(cc)", _SURROGATE + b")")  # same length
    with pytest.raises(DecodeError):
        _pb().Index.FromString(raw)
    proc = _convert_raw(tmp_path, raw)
    assert proc.returncode == 0, proc.stderr
    assert "warning: skipped document 'src/b.cpp'" in proc.stderr
    assert "refused with its text read as UTF-8" in proc.stderr
    delta = json.loads((tmp_path / "delta.json").read_text())
    assert delta["skipped_files"] == ["src/b.cpp"]
    assert "src/b.cpp" not in _names(delta)


def test_only_the_bytes_of_text_fields_change() -> None:
    pb = _pb()
    doc = pb.Document(relative_path="src/a.ts", text="body-ZZZ")
    occ = doc.occurrences.add(symbol="sym-ZZZ", range=[1, 2, 300])
    occ.override_documentation.append("over-ZZZ")
    info = doc.symbols.add(symbol="sym-ZZZ", display_name="name-ZZZ")
    info.signature_documentation.text = "sig-ZZZ"
    raw = doc.SerializeToString().replace(b"ZZZ", _SURROGATE)
    raw += b"\x9a\x06\x02\xff\xff"  # an unknown length-delimited field, kept as it is
    convert = _converter()
    fixed = convert._text_as_utf8(raw, pb.Document.DESCRIPTOR)
    assert len(fixed) == len(raw)
    changed = {i for i, (a, b) in enumerate(zip(raw, fixed, strict=True)) if a != b}
    text_at = [raw.index(t + _SURROGATE) + len(t) for t in (b"body-", b"over-", b"name-", b"sig-")]
    assert changed == {at + k for at in text_at for k in range(3)}
    assert fixed.count(b"sym-" + _SURROGATE) == 2  # the symbol, a name, is not rewritten
    assert convert._text_as_utf8(raw[:-3], pb.Document.DESCRIPTOR) == raw[:-3]


def _ts_index(tmp_path: Path, name: str = "ts.scip") -> Path:
    """One document of a scip-typescript index: `web`'s a.ts defines f."""
    pb = _pb()
    index = pb.Index()
    doc = index.documents.add()
    doc.relative_path = "web/a.ts"
    occ = doc.occurrences.add()
    occ.symbol = "scip-typescript npm web 1.0.0 `a.ts`/f()."
    occ.symbol_roles = pb.SymbolRole.Definition
    occ.range.extend([0, 1, 2])
    out = tmp_path / name
    out.write_bytes(index.SerializeToString())
    return out


def test_a_full_typescript_conversion_marks_the_full_feature(tmp_path: Path) -> None:
    """The TypeScript worker retires gone documents only on a pass the converter
    marks full: the --full backfill, and a config rebuild that reindexed every
    member (the harness passes --full then). A window, and a rebuild of fewer
    than every member, bound their claim and carry none."""
    full, _ = _convert(tmp_path, _ts_index(tmp_path), "--full")
    assert full.get("features") == ["full"]
    changed = _lines(tmp_path, "changed.txt", ["web/a.ts"])
    window, _ = _convert(tmp_path, _ts_index(tmp_path, "win.scip"), "--changed-files", str(changed))
    assert "features" not in window
    whole, _ = _convert(tmp_path, _ts_index(tmp_path, "all.scip"))
    assert "features" not in whole
