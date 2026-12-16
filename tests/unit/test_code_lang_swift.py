"""Swift fast-tier parsing: types, protocols, extensions and bodied members as symbols under
file-scoped names, call, construction and inheritance sites bound by `lane_units`, and
chunks cut on the member spans."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

pytest.importorskip("tree_sitter_swift")

from server.code.app.index.ingest_chunks import _chunks_for
from server.code.app.index.ingest_edges import _lane_site_edges
from server.code.app.index.ingest_parse import parse_for_ingest
from server.code.domain.extract import lang_swift
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.lane_tree import MAX_SIGNATURE
from server.code.domain.extract.lang_detect import detect_by_extension
from server.code.domain.extract.lang_swift import parse_swift, reference_sites
from server.code.domain.extract.name_scope import qualified_name_class
from server.code.domain.extract.treesitter import ParsedFile, file_symbol_id
from tests.unit.lane_walks import NameRepo, edge_rows, lane_edges, name_table

NOTE = b"""import Foundation

/// Draws itself as text.
public protocol Renderable {
    func render(width: Int) -> String
    init(raw: String)
    subscript(line: Int) -> String { get }
    var title: String { get }
}

public struct Note: Renderable {
    let id: Int
    var title: String

    init(raw: String) { self.init(id: 0, title: raw) }
    init(id: Int, title: String) { self.id = id; self.title = title }

    // The title, upper-cased.
    var shout: String { title.uppercased() }

    func render(width: Int) -> String { pad(title, width) }
    func render(for width: Int, prefix: String) -> String { prefix + render(width: width) }
    private func pad(_ s: String, _ n: Int) -> String { s }
    subscript(line: Int) -> String { title }
}

enum Priority: Int { case low, high }
actor Counter { func bump() { } }
/// The id of a note.
public typealias NoteID = Int
"""


def _parse(path: str, source: bytes) -> ParsedFile:
    pf, err = parse_for_ingest(path, source)
    assert err == "" and pf is not None
    return pf


def _symbols(pf: ParsedFile) -> dict[str, Any]:
    return {s.qualified_name: s for s in pf.symbols}


def _sites(source: bytes, path: str = "Sources/A.swift") -> list[tuple[int, str, str]]:
    return [
        (line, name, kind)
        for line, name, kind, _owner in reference_sites(parse_swift(path, source))
    ]


def test_detects_swift() -> None:
    assert detect_by_extension("Sources/Notes/Note.swift") == "swift"
    assert detect_by_extension("Note.SWIFT") == "swift"
    pf = _parse("Sources/Notes/Note.swift", NOTE)
    assert pf.lang == "swift" and pf.tree is not None
    # a dotted scope: the name gate reads the symbols as a script language's
    assert {qualified_name_class(s.qualified_name) for s in pf.symbols} == {"script"}
    root = parse_swift("main.swift", b"func report() { }\n").symbols
    assert [(s.qualified_name, qualified_name_class(s.qualified_name)) for s in root] == [
        ("root.main::report", "script")
    ]


def test_types_kinds_and_bodyless_protocol_requirements() -> None:
    pf = _parse("Sources/Notes/Note.swift", NOTE)
    types = {(s.qualified_name, s.kind, s.signature) for s in pf.symbols if s.kind != "function"}
    assert types == {
        ("Sources.Notes.Note::Renderable", "interface", "protocol Renderable"),
        ("Sources.Notes.Note::Note", "struct", "struct Note"),
        ("Sources.Notes.Note::Priority", "enum", "enum Priority"),
        ("Sources.Notes.Note::Counter", "class", "actor Counter"),
        ("Sources.Notes.Note::NoteID", "type", "typealias NoteID"),
    }
    cls = parse_swift("Sources/Store.swift", b"final class Store: BaseStore { }\n").symbols
    assert [(s.kind, s.signature) for s in cls] == [("class", "class Store")]
    # a protocol's requirements are functions without a body; a property requirement is none
    requirements = [
        (s.name, s.signature, s.has_body)
        for s in pf.symbols
        if s.qualified_name.startswith("Sources.Notes.Note::Renderable::")
    ]
    assert requirements == [
        ("render", "(width: Int) -> String", False),
        ("init", "(raw: String)", False),
        ("subscript", "(line: Int) -> String", False),
    ]


def test_extension_is_its_own_kind_and_its_members_read_under_the_type() -> None:
    src = b"""struct Note { }
extension Note: Equatable {
    func size() -> Int { 1 }
}
extension Notes.Archive where Item == Note {
    func compact() { }
}
"""
    names = [
        (s.qualified_name, s.kind, s.signature) for s in parse_swift("Note.swift", src).symbols
    ]
    # an extension is signed by its header, and named by the extended type's last name
    assert names == [
        ("root.Note::Note", "struct", "struct Note"),
        ("root.Note::Note", "type_extension", "extension Note: Equatable"),
        ("root.Note::Note::size", "function", "() -> Int"),
        ("root.Note::Archive", "type_extension", "extension Notes.Archive where Item == Note"),
        ("root.Note::Archive::compact", "function", "()"),
    ]
    # the type and its extension share a qualified name and keep apart by id
    note, ext = parse_swift("Note.swift", src).symbols[:2]
    assert note.id != ext.id


def test_repeated_extensions_type_members_and_return_type_overloads_keep_apart() -> None:
    src = b"""final class NotesViewController { class func make() -> Note { Note() } }
extension NotesViewController: UITableViewDataSource { }
extension NotesViewController: UITableViewDelegate { }
extension NotesViewController { func reload() { } }
extension NotesViewController { func close() { } }
struct Note {
    static func make() -> Note { Note() }
    func make() -> Note { self }
    func value() -> Int { 1 }
    func value() -> String { "" }
    static var empty: Note { Note() }
    var empty: Note { self }
}
#if os(iOS)
typealias Color = UIColor
#else
typealias Color = NSColor
#endif
"""
    symbols = parse_swift("Sources/VC.swift", src).symbols
    assert [(s.name, s.signature) for s in symbols if s.name != "Note"] == [
        ("NotesViewController", "class NotesViewController"),
        # a lone `class func` keeps its keyword outside the modifiers
        ("make", "class () -> Note"),
        ("NotesViewController", "extension NotesViewController: UITableViewDataSource"),
        ("NotesViewController", "extension NotesViewController: UITableViewDelegate"),
        ("NotesViewController", "extension NotesViewController"),
        ("reload", "()"),
        # a repeat of one header in the file takes its ordinal
        ("NotesViewController", "extension NotesViewController #2"),
        ("close", "()"),
        ("make", "static () -> Note"),
        ("make", "() -> Note"),
        ("value", "() -> Int"),
        ("value", "() -> String"),
        ("empty", "static property"),
        ("empty", "property"),
        ("Color", "typealias Color"),
        ("Color", "typealias Color #2"),
    ]
    # each keeps a row of its own: `code_symbols` keys a file's rows by qualified name and id
    assert len({(s.qualified_name, s.id) for s in symbols}) == len(symbols)


def test_a_repeat_of_a_signature_past_the_cap_keeps_its_ordinal() -> None:
    params = ", ".join(f"argument{i}: Int" for i in range(25))  # over 300 characters
    src = f"""struct Builder {{
#if DEBUG
    init({params}, debug: Bool) {{ }}
#else
    init({params}, release: Bool) {{ }}
#endif
}}
""".encode()
    inits = [s for s in parse_swift("Sources/Builder.swift", src).symbols if s.name == "init"]
    assert len(inits) == 2 and len(inits[0].signature) > 290
    # the two differ only past the cut, so the second is a repeat, its ordinal inside the cap
    assert inits[1].signature.endswith(" #2") and len(inits[1].signature) == MAX_SIGNATURE
    assert inits[0].id != inits[1].id


def test_init_deinit_subscript_and_computed_property() -> None:
    src = b"""class Store {
    var notes: [Note] = []
    var count: Int { notes.count }
    var first: Note? {
        get { notes.first }
        set { }
    }
    init() { }
    init?(path: String) { }
    deinit { }
    subscript(i: Int) -> Note { notes[i] }
    static func == (a: Store, b: Store) -> Bool { true }
}
"""
    members = [
        (s.name, s.signature, s.return_type)
        for s in parse_swift("Store.swift", src).symbols
        if s.kind == "function"
    ]
    assert members == [
        ("count", "property", "Int"),  # the stored `notes` is none
        ("first", "property", "Note?"),
        ("init", "()", ""),
        ("init", "(path: String)", ""),
        ("deinit", "", ""),
        ("subscript", "(i: Int) -> Note", "Note"),
        ("==", "static (a: Store, b: Store) -> Bool", "Bool"),
    ]
    inits = [s for s in parse_swift("Store.swift", src).symbols if s.name == "init"]
    assert len({s.qualified_name for s in inits}) == 1 and len({s.id for s in inits}) == 2
    # a property read and a subscript (`notes[i]`) call nothing
    assert _sites(src) == []


def test_typealias_overloads_doc_comment_and_return_type() -> None:
    pf = _parse("Sources/Notes/Note.swift", NOTE)
    by_qn = _symbols(pf)
    alias = by_qn["Sources.Notes.Note::NoteID"]
    assert (alias.kind, alias.start_line, alias.end_line) == ("type", 30, 30)
    assert alias.doc_comment == "/// The id of a note."
    assert by_qn["Sources.Notes.Note::Renderable"].doc_comment == "/// Draws itself as text."
    shout = by_qn["Sources.Notes.Note::Note::shout"]
    assert (shout.doc_comment, shout.return_type) == ("// The title, upper-cased.", "String")
    renders = [s for s in pf.symbols if s.qualified_name == "Sources.Notes.Note::Note::render"]
    assert [s.signature for s in renders] == [
        "(width: Int) -> String",
        "(for width: Int, prefix: String) -> String",
    ]
    assert len({s.id for s in renders}) == 2 and renders[0].return_type == "String"
    generic = parse_swift("A.swift", b"func go<T: P>(_ x: T) async throws -> [T]? { nil }\n")
    assert [(s.signature, s.return_type) for s in generic.symbols] == [
        ("<T: P>(_ x: T) -> [T]?", "[T]?")
    ]
    # nested functions read under the function around them
    nested = parse_swift("A.swift", b"func outer() {\n    func inner() { }\n    inner()\n}\n")
    assert [s.qualified_name for s in nested.symbols] == ["root.A::outer", "root.A::outer::inner"]


def test_a_mark_comment_is_no_doc_comment() -> None:
    src = b"""final class NotesViewController {
    // MARK: - Lifecycle
    func viewDidLoad() { }

    // MARK: - Actions
    /// Saves the open note.
    func save() { }
}
"""
    docs = {s.name: s.doc_comment for s in parse_swift("Sources/VC.swift", src).symbols}
    assert docs == {
        "NotesViewController": "",
        "viewDidLoad": "",
        "save": "/// Saves the open note.",
    }


def test_calls_bare_self_and_cross_file_navigation() -> None:
    pf = _parse("Sources/Notes/Note.swift", NOTE)
    calls = edge_rows(lane_edges(lang_swift, pf))
    # a bare call of a function the file defines once
    assert (
        "calls",
        "Sources.Notes.Note::Note::render",
        "Sources.Notes.Note::Note::pad",
        1.0,
    ) in calls
    # `render(width:)` is defined by the protocol and by the struct: ambiguous, no edge
    assert not any(to.endswith("::render") for _k, _f, to, _c in calls)
    store = parse_swift(
        "Sources/Store.swift",
        b"class Store {\n    func flush() { }\n    func save() { self.flush() }\n}\n",
    )
    assert ("calls", "Sources.Store::Store::save", "Sources.Store::Store::flush", 1.0) in edge_rows(
        lane_edges(lang_swift, store)
    )
    app = parse_swift(
        "Sources/App/Report.swift",
        b'struct Report {\n    func print(_ n: Note) -> String { n.pad("x", 2) }\n}\n',
    )
    repo = NameRepo(name_table(pf))
    edges = asyncio.run(_lane_site_edges(repo, "o", "n", app))  # type: ignore[arg-type]
    assert [(e.to_qualified_name, e.confidence, e.line) for e in edges] == [
        ("Sources.Notes.Note::Note::pad", 0.6, 2)
    ]
    assert repo.asked == ["pad"]
    # a member of the contextual type is a call of that member
    assert _sites(b"func f() -> Store { .make() }\n") == [(1, "make", "call")]


def test_capitalised_call_constructs_a_class_struct_or_enum() -> None:
    note = _parse("Sources/Notes/Note.swift", NOTE)
    caller = parse_swift(
        "Sources/Make.swift",
        b'func make() -> Any {\n    let a = Note(id: 1, title: "t")\n'
        b'    let b = Notes.Note(raw: "r")\n    let p = Priority(rawValue: 1)\n'
        b"    let c: Int? = decode<Int>()\n    return Box<Note>(a)\n}\n"
        b"func decode<T>() -> T? { nil }\n",
    )
    # a lower-case name with type arguments specializes a generic function: a call
    assert [(n, k) for _l, n, k, _o in reference_sites(caller)] == [
        ("Note", "new"),
        ("Note", "new"),
        ("Priority", "new"),
        ("decode", "bare"),
        ("Box", "new"),
    ]
    assert {
        (e.to_qualified_name, e.confidence, e.line) for e in lane_edges(lang_swift, caller, note)
    } == {
        ("Sources.Notes.Note::Note", 0.6, 2),
        ("Sources.Notes.Note::Note", 0.6, 3),
        ("Sources.Notes.Note::Priority", 0.6, 4),
        ("Sources.Make::decode", 1.0, 5),
    }


def test_an_extension_is_no_construction_or_inheritance_target() -> None:
    note = parse_swift("Sources/Notes/Note.swift", b"struct Note { }\n")
    note_ext = parse_swift(
        "Sources/Notes/Note+Renderable.swift", b"extension Note: Renderable { }\n"
    )
    make = parse_swift("Sources/App/Make.swift", b"func make() -> Note { Note() }\n")
    # the type, not the extension in another file that makes the name look ambiguous
    assert edge_rows(lane_edges(lang_swift, make, note, note_ext)) == {
        ("calls", "Sources.App.Make::make", "Sources.Notes.Note::Note", 0.6)
    }
    # a library type the repository extends: the extension is the only definition of the
    # name, and `Date()` constructs the library's type
    date_ext = parse_swift(
        "Sources/Util/Date+Format.swift", b'extension Date { func iso() -> String { "" } }\n'
    )
    clock = parse_swift("Sources/App/Clock.swift", b"func now() -> Date { Date() }\n")
    assert lane_edges(lang_swift, clock, date_ext) == []
    # a protocol with default implementations in another file
    protocol = parse_swift("Sources/Renderable.swift", b"protocol Renderable { }\n")
    defaults = parse_swift(
        "Sources/Renderable+Defaults.swift",
        b"extension Renderable { func describe() { } }\n",
    )
    page = parse_swift("Sources/Page.swift", b"struct Page: Renderable { }\n")
    assert edge_rows(lane_edges(lang_swift, page, protocol, defaults)) == {
        ("inherits", "Sources.Page::Page", "Sources.Renderable::Renderable", 0.6)
    }


def test_closure_parameters_and_locals_are_no_sites() -> None:
    src = b"""func run(handler: () -> Void, items: [Item]) {
    handler()
    items.forEach { item in item() }
    apply { (step: Int) in step() }
    items.sorted { $0() }
    let local = make()
    local()
    if let found = lookup() { found() }
    guard let next = advance() else { return }
    next()
    for each in items { each() }
    self.print()
    print(\"done\")
    defer { finish() }
    while let job = queue.next() { job() }
    do { try run() } catch let recover { recover() }
    switch event { case let .fire(callback): callback() default: break }
    switch event { case .later(let block): block() case .now(fallback): fallback() }
    for (key, value) in pairs { value() }
    let (left, right) = pair
    right()
    if case let .some(hit) = opt { hit() }
}
"""
    # the parameter, the closure parameters, `$0`, the `let`, `if let`, `guard let`,
    # `while let`, `catch let`, `case let`, `let` in a case pattern, `for`, tuple `let` and
    # `if case let` names are no sites, each bound nowhere else in `run`; `forEach`,
    # `sorted`, `print` and `defer` are library names
    assert _sites(src) == [
        (4, "apply", "bare"),
        (6, "make", "bare"),
        (8, "lookup", "bare"),
        (9, "advance", "bare"),
        (12, "print", "call"),  # a library name on `self` is a site
        (14, "finish", "bare"),
        (15, "next", "call"),
        (16, "run", "bare"),
        # a case without `let` matches a value, so the name is no binding
        (18, "fallback", "bare"),
    ]


def test_inheritance_clauses_and_extension_conformance() -> None:
    base = parse_swift("Sources/BaseStore.swift", b"open class BaseStore { }\n")
    renderable = parse_swift("Sources/Renderable.swift", b"protocol Renderable { }\n")
    pf = parse_swift(
        "Sources/Store.swift",
        b"final class Store: BaseStore, Renderable, Codable { }\n"
        b"struct Page { }\nextension Page: Renderable { }\n"
        b"protocol Printable: Renderable { }\nclass Box<T>: Foundation.BaseStore { }\n",
    )
    assert pf.inherits == [] and pf.includes == []
    store, page_ext = pf.symbols[0], pf.symbols[2]
    assert page_ext.signature == "extension Page: Renderable"
    inherits = {
        (e.from_symbol_id, e.from_qualified_name, e.to_qualified_name, e.confidence)
        for e in lane_edges(lang_swift, pf, base, renderable)
        if e.edge_kind == "inherits"
    }
    assert inherits == {
        (store.id, "Sources.Store::Store", "Sources.BaseStore::BaseStore", 0.6),
        (store.id, "Sources.Store::Store", "Sources.Renderable::Renderable", 0.6),
        # the conformance inherits from the extension, not from the struct
        (page_ext.id, "Sources.Store::Page", "Sources.Renderable::Renderable", 0.6),
        (pf.symbols[3].id, "Sources.Store::Printable", "Sources.Renderable::Renderable", 0.6),
        (pf.symbols[4].id, "Sources.Store::Box", "Sources.BaseStore::BaseStore", 0.6),
    }


def test_main_swift_top_level_binds_from_the_file_unit() -> None:
    src = b"""import Notes

let store = Store()
report(store.load())
store.save()

func report(_ s: String) { write(s) }
func write(_ s: String) { }
"""
    pf = parse_swift("Sources/App/main.swift", src)
    assert [(name, owner) for _line, name, _kind, owner in reference_sites(pf)] == [
        ("Store", -1),
        ("report", -1),
        ("load", -1),
        ("save", -1),
        ("write", 0),
    ]
    fid = file_symbol_id("Sources/App/main.swift")
    assert {
        (e.from_symbol_id, e.from_qualified_name, e.to_qualified_name)
        for e in lane_edges(lang_swift, pf)
    } == {
        (fid, "Sources/App/main.swift", "Sources.App.main::report"),
        (pf.symbols[0].id, "Sources.App.main::report", "Sources.App.main::write"),
    }


def test_no_includes_and_stamped_walker_adds_nothing() -> None:
    pf = _parse("Sources/Notes/Note.swift", NOTE)
    assert pf.includes == [] and pf.inherits == []
    assert extract_edges_and_misses(pf, {}) == ([], [])


def test_span_chunks_one_per_member_and_leaf_types() -> None:
    pf = _parse("Sources/Notes/Note.swift", NOTE)
    chunks, _prefixes, facets = _chunks_for(pf, pf.path, pf.source, 6000)
    assert facets == []
    units = [(c.scope.rsplit("::", 1)[-1], c.start_line) for c in chunks if c.kind == "function"]
    assert units == [
        # the protocol holds only requirements: it is one unit, its doc comment with it
        ("Renderable", 3),
        ("init", 15),
        ("init", 16),
        ("shout", 18),  # its comment line rides it
        ("render", 21),
        ("render", 22),
        ("pad", 23),
        ("subscript", 24),
        # the struct holds members: it is no unit; the types after it hold none
        ("Priority", 27),
        ("bump", 28),
        ("NoteID", 29),  # its doc comment rides it
    ]
    # an extension that only conforms its type holds no member: it is a unit
    page = parse_swift(
        "Sources/Page.swift",
        b"struct Page { func a() { } }\nextension Page: Renderable { }\n"
        b"extension Page { func b() { } }\n",
    )
    page_chunks, _prefixes, _facets = _chunks_for(page, page.path, page.source, 6000)
    assert [(c.scope, c.start_line) for c in page_chunks if c.kind == "function"] == [
        ("Sources.Page::Page::a", 1),
        ("Sources.Page::Page", 2),
        ("Sources.Page::Page::b", 3),
    ]
    header = next(c for c in chunks if c.kind == "file_header")
    assert (header.start_line, header.end_line) == (1, 2)
    others = "".join(c.content for c in chunks if c.kind == "other")
    assert "public struct Note: Renderable {" in others and "let id: Int" in others
    lines = pf.source.decode().splitlines()
    covered = {i for c in chunks for i in range(c.start_line, c.end_line + 1)}
    assert {i + 1 for i, line in enumerate(lines) if line.strip()} <= covered


def test_truncated_file_does_not_raise() -> None:
    other = parse_swift("Sources/Base.swift", b"open class Base { func save() { } }\n")
    for end in range(0, len(NOTE) + 1, 97):
        pf = parse_swift("Sources/Notes/Note.swift", NOTE[:end])
        lane_edges(lang_swift, pf, other)
        _chunks_for(pf, pf.path, pf.source, 6000)
