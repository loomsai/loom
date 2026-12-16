"""The SemanticDB→SCIP converter: symbol grammar in both directions, document
conversion, the directory walk, and the prefixed merges the harness uses to
fold each module's scip-java output and Scala documents into one pass index."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_HARNESS = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness"


def _converter():
    spec = importlib.util.spec_from_file_location(
        "semanticdb_to_scip_test", _HARNESS / "semanticdb_to_scip.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


c = _converter()

_PKG = "com.example:mini"
_VER = "0.1.0"


@pytest.mark.parametrize(
    ("symbol", "want_pkg", "want_descs"),
    [
        ("example/", ["example"], []),
        ("example/User#", ["example"], [("type", "User", None)]),
        ("example/User.", ["example"], [("term", "User", None)]),
        ("example/User#", ["example"], [("type", "User", None)]),
        (
            "example/User#greet().",
            ["example"],
            [("type", "User", None), ("method", "greet", None)],
        ),
        (
            "example/User#greet().(greeting)",
            ["example"],
            [("type", "User", None), ("method", "greet", None), ("param", "greeting", None)],
        ),
        (
            "example/User.adult().",
            ["example"],
            [("term", "User", None), ("method", "adult", None)],
        ),
        # an operator method on a type inside a package: backticks and a disambiguator
        ("scala/Int#`>=`(+3).", ["scala"], [("type", "Int", None), ("method", ">=", "+3")]),
        # the constructor's escaped name
        (
            "example/User#`<init>`().",
            ["example"],
            [("type", "User", None), ("method", "<init>", None)],
        ),
        # a type parameter (found on Spark's AttributeMap)
        (
            "org/apache/spark/AttributeMap#[A]",
            ["org", "apache", "spark"],
            [("type", "AttributeMap", None), ("tparam", "A", None)],
        ),
    ],
)
def test_parse_reads_the_semanticdb_grammar(symbol, want_pkg, want_descs):
    got_pkg, got_descs, is_local = c.parse_semanticdb_symbol(symbol)
    assert not is_local
    assert got_pkg == want_pkg
    assert got_descs == want_descs


def test_parse_passes_a_local_symbol_through():
    got_pkg, got_descs, is_local = c.parse_semanticdb_symbol("local0")
    assert is_local
    assert got_pkg is None and got_descs is None


@pytest.mark.parametrize(
    ("pkg", "descs", "want"),
    [
        # the descriptor chain is contiguous (the head's four fields are the
        # space-separated ones): scip-java and scip-clang spell symbols so,
        # and a consumer's full-coverage parse requires it
        (["example"], [("type", "User", None)], f"scip maven {_PKG} {_VER} example/User#"),
        (["example"], [("term", "User", None)], f"scip maven {_PKG} {_VER} example/User."),
        (
            ["example"],
            [("type", "User", None), ("method", "greet", None)],
            f"scip maven {_PKG} {_VER} example/User#greet().",
        ),
        (
            ["example"],
            [("type", "User", None), ("method", "greet", None), ("param", "greeting", None)],
            f"scip maven {_PKG} {_VER} example/User#greet().(greeting)",
        ),
        # a name outside the identifier charset is backtick-quoted, a backtick doubled
        (
            ["scala"],
            [("type", "Int", None), ("method", ">=", "+3")],
            f"scip maven {_PKG} {_VER} scala/Int#`>=`(+3).",
        ),
    ],
)
def test_format_writes_the_scip_grammar(pkg, descs, want):
    assert c.format_scip_symbol(pkg, descs, _PKG, _VER) == want


def test_format_escapes_a_backtick_by_doubling_it():
    got = c.format_scip_symbol(["example"], [("method", "a`b", None)], _PKG, _VER)
    assert got == f"scip maven {_PKG} {_VER} example/`a``b`()."


def _semanticdb():
    spec = importlib.util.spec_from_file_location(
        "semanticdb_pb2", _HARNESS / "vendor" / "semanticdb_pb2.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("semanticdb_pb2", mod)
    spec.loader.exec_module(mod)
    return sys.modules["semanticdb_pb2"]


def _scip():
    spec = importlib.util.spec_from_file_location("scip_pb2", _HARNESS / "vendor" / "scip_pb2.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("scip_pb2", mod)
    spec.loader.exec_module(mod)
    return sys.modules["scip_pb2"]


def _document(pb, uri: str = "src/main/scala/example/User.scala"):
    """A User case class with a method, its parameter and a companion object —
    one definition per symbol, one reference to `Int#` from outside the module."""
    doc = pb.TextDocument()
    doc.uri = uri
    doc.language = pb.Language.SCALA

    def occ(symbol, line, start, end, role):
        o = doc.occurrences.add()
        o.symbol = symbol
        o.range.start_line = line
        o.range.start_character = start
        o.range.end_line = line
        o.range.end_character = end
        o.role = role
        return o

    occ("example/User#", 2, 6, 10, pb.SymbolOccurrence.Role.DEFINITION)
    occ("example/User#greet().", 3, 6, 11, pb.SymbolOccurrence.Role.DEFINITION)
    occ("example/User#greet().(greeting)", 3, 12, 20, pb.SymbolOccurrence.Role.DEFINITION)
    occ("example/User.", 6, 5, 9, pb.SymbolOccurrence.Role.DEFINITION)
    occ("scala/Int#", 3, 25, 28, pb.SymbolOccurrence.Role.REFERENCE)
    # a local symbol passes through untouched
    occ("local0", 4, 4, 8, pb.SymbolOccurrence.Role.DEFINITION)

    for symbol, kind, name in (
        ("example/User#", pb.SymbolInformation.Kind.CLASS, "User"),
        ("example/User#greet().", pb.SymbolInformation.Kind.METHOD, "greet"),
        ("example/User.", pb.SymbolInformation.Kind.OBJECT, "User"),
    ):
        si = doc.symbols.add()
        si.symbol = symbol
        si.kind = kind
        si.display_name = name
    return doc


def test_convert_document_maps_symbols_roles_and_kinds():
    pb, scip_pb = _semanticdb(), _scip()
    doc = c.convert_document(_document(pb), _PKG, _VER)
    assert doc.relative_path == "src/main/scala/example/User.scala"
    assert doc.language == "Scala"

    by_symbol = {o.symbol: o for o in doc.occurrences}
    user = f"scip maven {_PKG} {_VER} example/User#"
    greet = f"scip maven {_PKG} {_VER} example/User#greet()."
    assert by_symbol[user].symbol_roles & scip_pb.Definition
    assert by_symbol[greet].symbol_roles & scip_pb.Definition
    assert f"scip maven {_PKG} {_VER} scala/Int#" in by_symbol
    assert not by_symbol[f"scip maven {_PKG} {_VER} scala/Int#"].symbol_roles & scip_pb.Definition
    # a local passes through in SCIP's own spelling (`local 0`, the space
    # included — `local0` would read as a scheme to a consumer)
    assert "local 0" in by_symbol

    # a same-line range stays three numbers
    assert list(by_symbol[user].range) == [2, 6, 10]

    infos = {si.symbol: si for si in doc.symbols}
    assert infos[user].kind == scip_pb.SymbolInformation.Kind.Class
    assert infos[greet].kind == scip_pb.SymbolInformation.Kind.Method
    assert (
        infos[f"scip maven {_PKG} {_VER} example/User."].kind
        == scip_pb.SymbolInformation.Kind.Object
    )
    assert infos[user].display_name == "User"


@pytest.mark.parametrize(
    ("uri", "path"),
    [
        ("src/my%20sources/A.scala", "src/my sources/A.scala"),
        ("src/caf%C3%A9/Prix%E2%82%AC.scala", "src/café/Prix€.scala"),
        ("src/50%25/A.scala", "src/50%/A.scala"),
        ("src/main/scala/A.scala", "src/main/scala/A.scala"),
    ],
)
def test_a_document_path_is_its_uri_decoded(uri: str, path: str):
    """The Scala plugin writes a document's uri percent-escaped; the index names the
    file as the tree does, which the change lists and the stored rows match."""
    out = c.convert_document(_document(_semanticdb(), uri), _PKG, _VER)
    assert out.relative_path == path


@pytest.mark.parametrize(
    "uri",
    [
        "",
        "/src/A.scala",
        "%2Fsrc/A.scala",
        "../A.scala",
        "src/%2E%2E/A.scala",
        "src/./A.scala",
        "src//A.scala",
        "src/",
        "src/a%00b.scala",
        "src/%FF.scala",
    ],
)
def test_a_document_whose_uri_names_no_file_under_the_root_is_refused(uri: str):
    """Rows under a name no tracked file has would never be re-emitted or retired,
    and the file the document stood for would keep its old rows."""
    with pytest.raises(ValueError, match="not a relative path"):
        c.convert_document(_document(_semanticdb(), uri), _PKG, _VER)


def test_the_cli_names_the_payload_whose_uri_is_refused(tmp_path, capsys):
    pb = _semanticdb()
    sem_dir = tmp_path / "META-INF" / "semanticdb"
    sem_dir.mkdir(parents=True)
    wrapper = pb.TextDocuments()
    wrapper.documents.append(_document(pb, "../escape/A.scala"))
    (sem_dir / "A.scala.semanticdb").write_bytes(wrapper.SerializeToString())
    out = tmp_path / "index.scip"
    rc = c.main(
        ["--sourceroot", str(tmp_path), "--semanticdb-dir", str(sem_dir), "--out", str(out)]
    )
    assert rc == 1
    assert "A.scala.semanticdb" in capsys.readouterr().err.splitlines()[-1]
    assert not out.exists()


def test_convert_document_writes_a_four_number_range_for_two_lines():
    pb = _semanticdb()
    doc = _document(pb)
    doc.occurrences[0].range.end_line = doc.occurrences[0].range.start_line + 2
    out = c.convert_document(doc, _PKG, _VER)
    user = f"scip maven {_PKG} {_VER} example/User#"
    by_symbol = {o.symbol: o for o in out.occurrences}
    assert list(by_symbol[user].range) == [2, 6, 4, 10]


def test_convert_document_skips_a_non_scala_document():
    pb = _semanticdb()
    doc = _document(pb)
    doc.language = pb.Language.JAVA
    out = c.convert_document(doc, _PKG, _VER)
    assert len(out.occurrences) == 0


def test_convert_directory_walks_the_semanticdb_tree(tmp_path):
    pb, scip_pb = _semanticdb(), _scip()
    sem_dir = tmp_path / "META-INF" / "semanticdb" / "example"
    sem_dir.mkdir(parents=True)
    for uri in ("src/main/scala/example/User.scala", "src/main/scala/example/Main.scala"):
        wrapper = pb.TextDocuments()
        wrapper.documents.append(_document(pb, uri))
        (sem_dir / (uri.rsplit("/", 1)[-1] + ".semanticdb")).write_bytes(
            wrapper.SerializeToString()
        )
    # a non-protobuf file in the tree is not a payload
    (sem_dir / "README.txt").write_text("not a payload")

    index = c.convert_directory(
        sourceroot=tmp_path, semanticdb_dir=sem_dir, package_name=_PKG, package_version=_VER
    )
    assert index.metadata.project_root == str(tmp_path)
    assert index.metadata.tool_info.name
    assert index.metadata.text_document_encoding == scip_pb.UTF8
    assert {d.relative_path for d in index.documents} == {
        "src/main/scala/example/User.scala",
        "src/main/scala/example/Main.scala",
    }


def test_a_scala_document_without_occurrences_retires_its_file_in_the_delta(tmp_path):
    """A file cut down to comments still emits a payload, whose document puts the file
    in the pass index, so the harness does not retire it: its document must reach the
    delta as an entry with no symbols, which the apply reads as "tombstone this file's
    compiler rows"."""
    pb = _semanticdb()
    sem_dir = tmp_path / "META-INF" / "semanticdb"
    sem_dir.mkdir(parents=True)
    empty = pb.TextDocument()
    empty.uri = "src/main/scala/example/Gone.scala"
    empty.language = pb.Language.SCALA
    wrapper = pb.TextDocuments()
    wrapper.documents.extend([_document(pb), empty])
    (sem_dir / "example.semanticdb").write_bytes(wrapper.SerializeToString())
    index = c.convert_directory(
        sourceroot=tmp_path, semanticdb_dir=sem_dir, package_name=_PKG, package_version=_VER
    )
    out = tmp_path / "index.scip"
    out.write_bytes(index.SerializeToString())

    spec = importlib.util.spec_from_file_location(
        "semanticdb_test_delta_converter", _HARNESS / "scip_to_delta.py"
    )
    assert spec is not None and spec.loader is not None
    delta_converter = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = delta_converter
    spec.loader.exec_module(delta_converter)
    paths = {"src/main/scala/example/User.scala", "src/main/scala/example/Gone.scala"}
    delta = delta_converter.convert(str(out), paths, [], "c" * 40, "", source_root="")
    by_path = {f["path"]: f for f in delta["files"]}
    assert set(by_path) == paths
    assert by_path["src/main/scala/example/User.scala"]["symbols"]
    gone = by_path["src/main/scala/example/Gone.scala"]
    assert gone["symbols"] == [] and gone["edges"] == [] and not gone["deleted"]


def test_append_documents_merges_by_relative_path_with_the_appended_winning():
    pb, scip_pb = _semanticdb(), _scip()

    base = scip_pb.Index()
    java_doc = base.documents.add()
    java_doc.relative_path = "src/main/java/example/App.java"
    java_doc.language = ""
    (java_doc.occurrences.add()).symbol = f"semanticdb maven {_PKG} {_VER} example/App#"

    other = scip_pb.Index()
    other.documents.append(c.convert_document(_document(pb), _PKG, _VER))
    dup = c.convert_document(_document(pb), _PKG, _VER)
    dup.relative_path = "src/main/java/example/App.java"  # the same path as the base doc
    dup.occurrences[0].symbol = "replaced"
    other.documents.append(dup)

    positions = {"src/main/java/example/App.java": 0}
    c.append_documents(base, other, positions)
    by_path = {d.relative_path: d for d in base.documents}
    assert positions == {
        "src/main/java/example/App.java": 0,
        "src/main/scala/example/User.scala": 1,
    }  # kept current for the next part
    assert set(by_path) == {
        "src/main/java/example/App.java",
        "src/main/scala/example/User.scala",
    }
    assert by_path["src/main/java/example/App.java"].occurrences[0].symbol == "replaced"


def test_the_cli_merges_an_existing_index_with_a_path_prefix(tmp_path, capsys):
    """The harness builds one index per pass: each module's scip-java output
    and each semanticdb tree merges into it, the module's directory prefixed
    onto every document path (the delta converter then scopes qualified names
    from the prefixed paths, unprefixed)."""
    scip_pb = _scip()
    base = scip_pb.Index()
    java_doc = base.documents.add()
    java_doc.relative_path = "src/main/java/example/App.java"
    (java_doc.occurrences.add()).symbol = "semanticdb maven maven/com.example/demo 1.0 example/App#"
    module_index = tmp_path / "mod.scip"
    module_index.write_bytes(base.SerializeToString())

    out = tmp_path / "pass.scip"

    rc = c.main(
        [
            "--sourceroot",
            str(tmp_path),
            "--out",
            str(out),
            "--merge-from",
            str(module_index),
            "--prefix",
            "java-mod",
        ]
    )
    assert rc == 0
    merged = scip_pb.Index()
    merged.ParseFromString(out.read_bytes())
    assert [d.relative_path for d in merged.documents] == [
        "java-mod/src/main/java/example/App.java"
    ]
    assert merged.documents[0].occurrences[0].symbol.startswith("semanticdb maven")


def test_the_cli_prefixes_the_semanticdb_documents_it_produces(tmp_path):
    pb, scip_pb = _semanticdb(), _scip()
    sem_dir = tmp_path / "META-INF" / "semanticdb"
    sem_dir.mkdir(parents=True)
    wrapper = pb.TextDocuments()
    wrapper.documents.append(_document(pb))
    (sem_dir / "User.scala.semanticdb").write_bytes(wrapper.SerializeToString())

    out = tmp_path / "pass.scip"
    rc = c.main(
        [
            "--sourceroot",
            str(tmp_path),
            "--semanticdb-dir",
            str(sem_dir),
            "--package-name",
            _PKG,
            "--package-version",
            _VER,
            "--out",
            str(out),
            "--prefix",
            "scala-mod",
        ]
    )
    assert rc == 0
    index = scip_pb.Index()
    index.ParseFromString(out.read_bytes())
    assert [d.relative_path for d in index.documents] == [
        "scala-mod/src/main/scala/example/User.scala"
    ]


def test_excluded_payload_files_are_not_converted(tmp_path):
    """A directory can hold a tracked fixture beside fresh compiler output:
    the harness passes the tracked ones by --exclude, and the converter must
    not read them."""
    pb, scip_pb = _semanticdb(), _scip()
    sem_dir = tmp_path / "META-INF" / "semanticdb"
    sem_dir.mkdir(parents=True)
    keep = pb.TextDocuments()
    keep.documents.append(_document(pb, "src/main/scala/example/User.scala"))
    (sem_dir / "User.scala.semanticdb").write_bytes(keep.SerializeToString())
    excluded = pb.TextDocuments()
    excluded.documents.append(_document(pb, "src/main/scala/example/Old.scala"))
    stale = sem_dir / "Old.scala.semanticdb"
    stale.write_bytes(excluded.SerializeToString())

    index = scip_pb.Index()
    index.metadata.project_root = str(tmp_path)
    c.main(
        [
            "--sourceroot",
            str(tmp_path),
            "--semanticdb-dir",
            str(sem_dir),
            "--package-name",
            _PKG,
            "--out",
            str(tmp_path / "index.scip"),
            "--exclude",
            str(stale),
        ]
    )
    idx = scip_pb.Index()
    idx.ParseFromString((tmp_path / "index.scip").read_bytes())
    paths = [d.relative_path for d in idx.documents]
    assert paths == ["src/main/scala/example/User.scala"]


def test_the_cli_merges_the_parts_once_with_a_later_path_winning(tmp_path, capsys):
    """The harness writes each conversion to a part of the pass index of its own
    and merges every part in one run, so no call reads the growing index back.
    The output is written whole, whatever file was there; a path a later part
    holds wins. `--paths-out` lists the merged index's document paths, each
    NUL-terminated, for the harness's retirement of an undocumented source."""
    scip_pb = _scip()

    def part(name: str, *docs: tuple[str, str]) -> str:
        index = scip_pb.Index()
        for path, symbol in docs:
            doc = index.documents.add()
            doc.relative_path = path
            (doc.occurrences.add()).symbol = symbol
        (tmp_path / name).write_bytes(index.SerializeToString())
        return str(tmp_path / name)

    first = part("000001.scip", ("a/A.java", "first"), ("a/B.scala", "kept"))
    second = part("000002.scip", ("a/A.java", "second"), ("b/C.scala", "other module"))
    out = tmp_path / "index.scip"
    out.write_bytes(
        scip_pb.Index(documents=[scip_pb.Document(relative_path="stale")]).SerializeToString()
    )

    rc = c.main(
        [
            "--sourceroot",
            str(tmp_path),
            "--out",
            str(out),
            "--merge-from",
            first,
            "--merge-from",
            second,
            "--paths-out",
            str(tmp_path / "paths"),
        ]
    )
    assert rc == 0
    assert (tmp_path / "paths").read_bytes() == b"a/A.java\0a/B.scala\0b/C.scala\0"
    merged = scip_pb.Index()
    merged.ParseFromString(out.read_bytes())
    assert {d.relative_path: d.occurrences[0].symbol for d in merged.documents} == {
        "a/A.java": "second",
        "a/B.scala": "kept",
        "b/C.scala": "other module",
    }
    assert merged.metadata.project_root == str(tmp_path)
