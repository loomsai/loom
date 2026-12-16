"""The vendored SCIP and SemanticDB bindings import, decode their payloads, match the
vendored schemas, and match the checksums the vendor README records."""

from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
from pathlib import Path

_VENDOR = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "vendor"


def _load_pb2(name: str):
    spec = importlib.util.spec_from_file_location(name, _VENDOR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return sys.modules[name]


def _scip_pb2():
    return _load_pb2("scip_pb2")


def _semanticdb_pb2():
    return _load_pb2("semanticdb_pb2")


def test_an_index_round_trips_through_the_bindings() -> None:
    pb = _scip_pb2()
    index = pb.Index()
    index.metadata.project_root = "file:///repo"
    doc = index.documents.add()
    doc.relative_path = "src/a.cpp"
    occ = doc.occurrences.add()
    occ.symbol = "scip-clang cxx . . DB/f(ab)."
    occ.symbol_roles = pb.SymbolRole.Definition
    occ.range.extend([3, 4, 5])
    info = doc.symbols.add()
    info.symbol = occ.symbol
    info.kind = pb.SymbolInformation.Kind.Function

    decoded = pb.Index()
    decoded.ParseFromString(index.SerializeToString())
    assert decoded.metadata.project_root == "file:///repo"
    (d,) = decoded.documents
    assert d.relative_path == "src/a.cpp"
    assert list(d.occurrences[0].range) == [3, 4, 5]
    assert d.symbols[0].kind == pb.SymbolInformation.Kind.Function


def test_the_bindings_carry_every_top_level_type_of_the_schema() -> None:
    pb = _scip_pb2()
    proto = (_VENDOR / "scip.proto").read_text()
    messages = set(re.findall(r"(?m)^message\s+(\w+)", proto))
    enums = set(re.findall(r"(?m)^enum\s+(\w+)", proto))
    assert messages and enums
    assert messages == set(pb.DESCRIPTOR.message_types_by_name)
    assert enums == set(pb.DESCRIPTOR.enum_types_by_name)


def test_a_semanticdb_payload_round_trips_through_the_bindings() -> None:
    pb = _semanticdb_pb2()
    docs = pb.TextDocuments()
    doc = docs.documents.add()
    doc.uri = "src/main/scala/example/User.scala"
    doc.language = pb.Language.SCALA
    occ = doc.occurrences.add()
    occ.symbol = "example/User#greet()."
    occ.role = pb.SymbolOccurrence.Role.DEFINITION
    occ.range.start_line = 3
    occ.range.start_character = 6
    occ.range.end_character = 11
    info = doc.symbols.add()
    info.symbol = occ.symbol
    info.kind = pb.SymbolInformation.Kind.METHOD
    info.display_name = "greet"

    decoded = pb.TextDocuments()
    decoded.ParseFromString(docs.SerializeToString())
    (d,) = decoded.documents
    assert d.uri == "src/main/scala/example/User.scala"
    assert d.language == pb.Language.SCALA
    assert d.occurrences[0].symbol == "example/User#greet()."
    assert d.occurrences[0].role == pb.SymbolOccurrence.Role.DEFINITION
    assert (d.occurrences[0].range.start_line, d.occurrences[0].range.end_character) == (3, 11)
    assert d.symbols[0].kind == pb.SymbolInformation.Kind.METHOD
    assert d.symbols[0].display_name == "greet"


def test_the_semanticdb_bindings_carry_every_top_level_type_of_the_schema() -> None:
    pb = _semanticdb_pb2()
    proto = (_VENDOR / "semanticdb.proto").read_text()
    messages = set(re.findall(r"(?m)^message\s+(\w+)", proto))
    enums = set(re.findall(r"(?m)^enum\s+(\w+)", proto))
    assert messages and enums
    assert messages == set(pb.DESCRIPTOR.message_types_by_name)
    assert enums == set(pb.DESCRIPTOR.enum_types_by_name)
    # the vendored copy carries no scalapb import or options: protoc cannot resolve
    # them without the ScalaPB plugin, and the Python bindings need none of it
    assert "scalapb" not in proto


def test_the_vendor_readme_records_the_files_checksums() -> None:
    readme = (_VENDOR / "README.md").read_text()
    for name in (
        "scip.proto",
        "scip_pb2.py",
        "semanticdb.proto",
        "semanticdb_pb2.py",
    ):
        digest = hashlib.sha256((_VENDOR / name).read_bytes()).hexdigest()
        row = next(line for line in readme.splitlines() if line.startswith(f"| `{name}`"))
        assert digest in row, f"{name}: README records a different sha256 than {digest}"
