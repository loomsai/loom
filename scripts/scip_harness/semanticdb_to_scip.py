#!/usr/bin/env python3
"""Convert SemanticDB payloads (semanticdb-scalac, or the Scala 3 compiler) into a SCIP index.

The Scala lane of the JVM compiler tier: a Maven build with the
semanticdb-scalac compiler plugin, or an sbt build with SemanticDB on, emits
`.semanticdb` files under its `target/` directories; this tool walks them into
one `Index` whose symbols carry the SCIP package `--package-name` gives, ready
for `scip_to_delta.py` (or any SCIP consumer). `--merge-from` folds the
documents of other indexes in, a path a later one holds winning: the harness
writes each module's documents to a part of the pass index of their own and
merges the parts once, at the end of the pass. `--out` is written whole, and
`--paths-out` lists its document paths, NUL-terminated: the harness retires a
changed source the pass index holds no document for.

    semanticdb_to_scip.py --sourceroot <dir> [--semanticdb-dir <dir> \
        --package-name <package> --package-version <version>] \
        [--merge-from <index.scip>]... [--prefix <module dir>] [--out <index.scip>] \
        [--paths-out <paths>]
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import urllib.parse
from pathlib import Path

_VENDOR = Path(__file__).resolve().parent / "vendor"
if str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))

try:
    import scip_pb2
    import semanticdb_pb2
except Exception as e:  # an ImportError, or protobuf's VersionError for an old runtime
    raise SystemExit(
        f"cannot load the vendored bindings ({e}): this tool needs protobuf>=7.35.1"
    ) from e

TOOL_NAME = "semanticdb_to_scip"
TOOL_VERSION = "0.1.0"

# ---------------------------------------------------------------------------
# The SemanticDB symbol grammar: "example/User#greet().(greeting)"
# ---------------------------------------------------------------------------

_SIMPLE_STOP = set("/#.`([")
_SCIP_IDENT_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_+$-")


def _read_escaped(s: str, i: int) -> tuple[str, int]:
    """Read a backtick-quoted name starting at s[i]; SemanticDB escapes a
    backtick inside the quotes by doubling it."""
    assert s[i] == "`"
    j = i + 1
    name: list[str] = []
    while j < len(s):
        if s[j] == "`":
            if j + 1 < len(s) and s[j + 1] == "`":
                name.append("`")
                j += 2
                continue
            return "".join(name), j + 1
        name.append(s[j])
        j += 1
    raise ValueError(f"unterminated backtick in symbol: {s!r}")


def parse_semanticdb_symbol(sym: str) -> tuple[list[str] | None, list[tuple] | None, bool]:
    """Parse a SemanticDB symbol string into (package segments, descriptors,
    is_local). A descriptor is (kind, name, disambiguator) with kind in
    {namespace, type, term, method, param, tparam}; a local symbol has no
    descriptors at all."""
    if sym and not any(ch in sym for ch in "/#.`("):
        return None, None, True

    package: list[str] = []
    descs: list[tuple] = []
    i = 0
    n = len(sym)
    while i < n:
        if sym[i] == "`":
            name, i = _read_escaped(sym, i)
        elif sym[i] == "(":
            j = sym.find(")", i)
            if j < 0:
                raise ValueError(f"bad parameter descriptor in {sym!r}")
            descs.append(("param", sym[i + 1 : j], None))
            i = j + 1
            continue
        elif sym[i] == "[":
            j = sym.find("]", i)
            if j < 0:
                raise ValueError(f"bad type-parameter descriptor in {sym!r}")
            descs.append(("tparam", sym[i + 1 : j], None))
            i = j + 1
            continue
        else:
            j = i
            while j < n and sym[j] not in _SIMPLE_STOP:
                j += 1
            if j == i:
                raise ValueError(f"empty name at {i} in {sym!r}")
            if j >= n:
                raise ValueError(f"name without descriptor suffix in {sym!r}")
            name = sym[i:j]
            i = j

        if i >= n:
            raise ValueError(f"dangling name {name!r} in {sym!r}")
        ch = sym[i]
        if ch == "/":
            if descs:
                # a package declared inside a type: a namespace descriptor
                descs.append(("namespace", name, None))
            else:
                package.append(name)
            i += 1
        elif ch == "#":
            descs.append(("type", name, None))
            i += 1
        elif ch == ".":
            descs.append(("term", name, None))
            i += 1
        elif ch == "(":
            j = sym.find(")", i)
            if j < 0:
                raise ValueError(f"unterminated method descriptor in {sym!r}")
            disambig = sym[i + 1 : j] or None
            if sym[j + 1 : j + 2] != ".":
                raise ValueError(f"method descriptor missing '.' in {sym!r}")
            descs.append(("method", name, disambig))
            i = j + 2
        elif ch == "[":
            j = sym.find("]", i)
            if j < 0:
                raise ValueError(f"bad type-parameter suffix in {sym!r}")
            descs.append(("type", name, None))
            descs.append(("tparam", sym[i + 1 : j], None))
            i = j + 1
        else:
            raise ValueError(f"unexpected character {ch!r} in {sym!r}")
    return package, descs, False


# ---------------------------------------------------------------------------
# The SCIP symbol grammar: "scip maven <name> <version> example/User#greet()."
# — four space-separated head fields, then a CONTIGUOUS descriptor chain
# (scip-java and scip-clang spell symbols so, and a consumer's whole-chain
# parse requires it).
# ---------------------------------------------------------------------------


def _scip_escape(name: str) -> str:
    """Quote a name whose characters leave the SCIP identifier set."""
    if name and all(ch in _SCIP_IDENT_CHARS for ch in name):
        return name
    return "`" + name.replace("`", "``") + "`"


def format_scip_symbol(
    package_segments: list[str] | None,
    descriptors: list[tuple] | None,
    package_name: str,
    package_version: str,
) -> str:
    chain: list[str] = []
    for seg in package_segments or []:
        chain.append(_scip_escape(seg) + "/")
    for kind, name, disambig in descriptors or []:
        esc = _scip_escape(name)
        if kind == "namespace":
            chain.append(esc + "/")
        elif kind == "type":
            chain.append(esc + "#")
        elif kind == "term":
            chain.append(esc + ".")
        elif kind == "method":
            chain.append(esc + (f"({disambig})." if disambig else "()."))
        elif kind == "param":
            chain.append("(" + esc + ")")
        elif kind == "tparam":
            chain.append("[" + esc + "]")
        else:
            raise ValueError(f"unknown descriptor kind: {kind!r}")
    return " ".join(["scip", "maven", package_name, package_version, "".join(chain)])


_LOCAL_RE = re.compile(r"^local(\d+)$")


def convert_symbol(sym: str, package_name: str, package_version: str) -> str:
    pkg, descs, is_local = parse_semanticdb_symbol(sym)
    if is_local:
        # SCIP spells a local `local 0` (the space included); SemanticDB
        # `local0`. A consumer reads the first token of a symbol as its
        # scheme, so the unspaced form would read as one.
        return _LOCAL_RE.sub(r"local \1", sym)
    return format_scip_symbol(pkg, descs, package_name, package_version)


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

_KIND_MAP = {
    semanticdb_pb2.SymbolInformation.Kind.PACKAGE: scip_pb2.SymbolInformation.Kind.Namespace,
    semanticdb_pb2.SymbolInformation.Kind.PACKAGE_OBJECT: scip_pb2.SymbolInformation.Kind.Object,
    semanticdb_pb2.SymbolInformation.Kind.CLASS: scip_pb2.SymbolInformation.Kind.Class,
    semanticdb_pb2.SymbolInformation.Kind.OBJECT: scip_pb2.SymbolInformation.Kind.Object,
    semanticdb_pb2.SymbolInformation.Kind.TRAIT: scip_pb2.SymbolInformation.Kind.Interface,
    semanticdb_pb2.SymbolInformation.Kind.INTERFACE: scip_pb2.SymbolInformation.Kind.Interface,
    semanticdb_pb2.SymbolInformation.Kind.FIELD: scip_pb2.SymbolInformation.Kind.Field,
    semanticdb_pb2.SymbolInformation.Kind.METHOD: scip_pb2.SymbolInformation.Kind.Method,
    semanticdb_pb2.SymbolInformation.Kind.CONSTRUCTOR: scip_pb2.SymbolInformation.Kind.Constructor,
    semanticdb_pb2.SymbolInformation.Kind.LOCAL: scip_pb2.SymbolInformation.Kind.Variable,
    semanticdb_pb2.SymbolInformation.Kind.PARAMETER: scip_pb2.SymbolInformation.Kind.Parameter,
    semanticdb_pb2.SymbolInformation.Kind.SELF_PARAMETER: scip_pb2.SymbolInformation.Kind.Parameter,
    semanticdb_pb2.SymbolInformation.Kind.TYPE_PARAMETER: (
        scip_pb2.SymbolInformation.Kind.TypeParameter
    ),
    semanticdb_pb2.SymbolInformation.Kind.TYPE: scip_pb2.SymbolInformation.Kind.AssociatedType,
    semanticdb_pb2.SymbolInformation.Kind.MACRO: scip_pb2.SymbolInformation.Kind.Macro,
}


def document_path(uri: str) -> str:
    """A SemanticDB document's path under its source root: the uri the Scala plugin
    writes percent-escaped (`src/my%20sources/A.scala`), decoded, so the index names
    the file as the tree does and the change lists and stored rows match it. A uri
    that decodes to no relative path under the root (empty, absolute, an empty, `.`
    or `..` segment, a NUL, bytes that are not UTF-8) raises ValueError: rows under a
    name no tracked file has would never be re-emitted or retired."""
    try:
        path = urllib.parse.unquote(uri, errors="strict")
    except UnicodeDecodeError:
        path = ""
    segments = path.split("/")
    if not path or path.startswith("/") or "\0" in path or {"", ".", ".."} & set(segments):
        raise ValueError(f"document uri {uri!r} is not a relative path under the source root")
    return path


def convert_document(doc, package_name: str, package_version: str):
    """One TextDocument → one SCIP Document. The Scala plugin emits Scala
    documents only; a document of another language (a metacp payload) has
    nothing for this lane."""
    out = scip_pb2.Document()
    if doc.language != semanticdb_pb2.Language.SCALA:
        return out
    out.language = "Scala"
    out.relative_path = document_path(doc.uri)

    kind_by_symbol: dict[str, int] = {}
    display_by_symbol: dict[str, str] = {}
    for si in doc.symbols:
        kind_by_symbol[si.symbol] = si.kind
        if si.display_name:
            display_by_symbol[si.symbol] = si.display_name

    defined: set[str] = set()
    for occ in doc.occurrences:
        o = out.occurrences.add()
        r = occ.range
        if r.start_line == r.end_line:
            o.range.extend([r.start_line, r.start_character, r.end_character])
        else:
            o.range.extend([r.start_line, r.start_character, r.end_line, r.end_character])
        o.symbol = convert_symbol(occ.symbol, package_name, package_version)
        if occ.role == semanticdb_pb2.SymbolOccurrence.Role.DEFINITION:
            o.symbol_roles |= scip_pb2.SymbolRole.Definition
            defined.add(occ.symbol)

    for sym in sorted(defined):
        si = out.symbols.add()
        si.symbol = convert_symbol(sym, package_name, package_version)
        si.kind = _KIND_MAP.get(
            kind_by_symbol.get(sym, semanticdb_pb2.SymbolInformation.Kind.UNKNOWN_KIND),
            scip_pb2.SymbolInformation.Kind.UnspecifiedKind,
        )
        if sym in display_by_symbol:
            si.display_name = display_by_symbol[sym]
    return out


def _new_index(sourceroot: str) -> scip_pb2.Index:
    """An index with no documents, whose paths are relative to `sourceroot`."""
    index = scip_pb2.Index()
    index.metadata.project_root = str(Path(sourceroot).absolute())
    index.metadata.tool_info.name = TOOL_NAME
    index.metadata.tool_info.version = TOOL_VERSION
    index.metadata.text_document_encoding = scip_pb2.TextEncoding.UTF8
    return index


def convert_directory(
    sourceroot: str,
    semanticdb_dir: str,
    package_name: str,
    package_version: str,
    exclude: set[str] | None = None,
) -> scip_pb2.Index:
    index = _new_index(sourceroot)
    index.metadata.tool_info.arguments.append(f"semanticdb-dir={semanticdb_dir}")

    for root, _dirs, files in os.walk(semanticdb_dir):
        for fn in sorted(files):
            if not fn.endswith(".semanticdb"):
                continue
            if exclude and str((Path(root) / fn).resolve()) in exclude:
                continue  # a tracked fixture beside fresh output: not a payload
            wrapper = semanticdb_pb2.TextDocuments()
            wrapper.ParseFromString((Path(root) / fn).read_bytes())
            for doc in wrapper.documents:
                try:
                    converted = convert_document(doc, package_name, package_version)
                except ValueError as e:
                    raise ValueError(f"{Path(root) / fn}: {e}") from e
                # A Scala document with no occurrences (a file cut down to comments)
                # still joins: the pass index then holds a document for the file, so
                # the harness does not retire it, and only its empty entry in the
                # delta retires the file's earlier compiler rows.
                if converted.relative_path:
                    index.documents.append(converted)
    return index


def append_documents(index: scip_pb2.Index, other: scip_pb2.Index, by_path: dict[str, int]) -> None:
    """Fold `other`'s documents into `index`, replacing a document of the
    same relative path (the appended index wins). `by_path` maps each of
    `index`'s paths to its position and is kept current, so a merge of many
    parts reads each document once. The merged index keeps `index`'s metadata:
    the paths of both are relative to one run root."""
    for doc in other.documents:
        at = by_path.get(doc.relative_path)
        if at is None:
            by_path[doc.relative_path] = len(index.documents)
            index.documents.append(doc)
        else:
            index.documents[at].CopyFrom(doc)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sourceroot", required=True, help="the build's root (project_root metadata)")
    p.add_argument(
        "--semanticdb-dir",
        default="",
        help="a META-INF/semanticdb directory a build wrote under a target/ (main or test "
        "output) to convert",
    )
    p.add_argument(
        "--merge-from",
        action="append",
        default=[],
        help="an index (a module's scip-java output, a part of the pass index) whose "
        "documents join --out; repeatable, a path a later one holds wins",
    )
    p.add_argument(
        "--prefix",
        default="",
        help="the module directory prefixed onto every document path",
    )
    p.add_argument(
        "--package-name",
        default="",
        help="the SCIP package: a Maven module's groupId:artifactId, or sbt/<project> "
        "for an sbt project",
    )
    p.add_argument("--package-version", default="0.0.0")
    p.add_argument("--out", default="index.scip", help="the index written, replacing any file")
    p.add_argument("--paths-out", default="", help="a file listing --out's document paths")
    p.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="a payload file to skip (a tracked fixture beside fresh output)",
    )
    a = p.parse_args(argv)
    if not a.semanticdb_dir and not a.merge_from:
        p.error("nothing to do: pass --semanticdb-dir or --merge-from")

    prefix = a.prefix.strip("/") + "/" if a.prefix.strip("/") else ""
    index = _new_index(a.sourceroot)
    by_path: dict[str, int] = {}
    for merged in a.merge_from:
        other = scip_pb2.Index()
        other.ParseFromString(Path(merged).read_bytes())
        for doc in other.documents:
            doc.relative_path = prefix + doc.relative_path
        append_documents(index, other, by_path)
    if a.semanticdb_dir:
        try:
            produced = convert_directory(
                a.sourceroot,
                a.semanticdb_dir,
                a.package_name,
                a.package_version,
                exclude={str(Path(f).resolve()) for f in a.exclude},
            )
        except ValueError as e:
            # the harness fails the module on it, naming this line: nothing uploads
            print(f"semanticdb_to_scip: {e}", file=sys.stderr)
            return 1
        for doc in produced.documents:
            doc.relative_path = prefix + doc.relative_path
        append_documents(index, produced, by_path)
    if a.semanticdb_dir:
        index.metadata.tool_info.arguments.append(f"semanticdb-dir={a.semanticdb_dir}")

    blob = index.SerializeToString()
    Path(a.out).write_bytes(blob)
    if a.paths_out:
        Path(a.paths_out).write_bytes(b"".join(os.fsencode(path) + b"\0" for path in by_path))
    n_occ = sum(len(d.occurrences) for d in index.documents)
    n_def = sum(
        1
        for d in index.documents
        for o in d.occurrences
        if o.symbol_roles & scip_pb2.SymbolRole.Definition
    )
    print(
        f"{a.out}: {len(index.documents)} documents, {n_occ} occurrences ({n_def} definitions),"
        f" {len(blob) / 1024.0:.1f} KiB"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
