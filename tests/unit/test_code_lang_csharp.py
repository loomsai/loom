"""C# fast-tier parsing: types and bodied members as symbols under file-scoped names, call,
`new` and base-list sites bound by `lane_units`, chunks cut on the member spans, and route
facets that ride the symbol stage."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

pytest.importorskip("tree_sitter_c_sharp")

from server.code.app.index.ingest_chunks import _chunks_for
from server.code.app.index.ingest_edges import _lane_site_edges
from server.code.app.index.ingest_parse import _facets_ride_symbols, parse_for_ingest
from server.code.domain.extract import lang_csharp
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.lang_csharp import parse_csharp, reference_sites
from server.code.domain.extract.lang_detect import detect_by_extension
from server.code.domain.extract.name_scope import qualified_name_class
from server.code.domain.extract.treesitter import ParsedFile, file_symbol_id
from tests.unit.lane_walks import NameRepo, edge_rows, lane_edges, name_table

INVOICE = b"""using System;
namespace Acme.Billing;

/// <summary>A bill.</summary>
public sealed class Invoice : Entity, IAuditable, Acme.Core.IClock
{
    public decimal Amount { get; set; }
    public decimal Doubled => Amount * 2;
    public int this[int i] { get { return i; } }

    public Invoice(Guid id) : base(id) { }
    ~Invoice() { }
    public static Invoice operator +(Invoice a, Invoice b) => a;
    public static implicit operator decimal(Invoice a) => a.Amount;

    // The total.
    public async Task<decimal> Total(int id) { return Subtotal() + id; }
    public decimal Total(string id) => 0;
    private decimal Subtotal() => Amount;
    public abstract void Audit();
}

public record LineItem(string Sku, decimal Price);
public record struct Point(int X, int Y);
public struct Money { }
public interface IAuditable { void Audit(); }
public enum Status { Draft, Paid }
public delegate void Handler(int code);
"""


def _parse(path: str, source: bytes) -> ParsedFile:
    pf, err = parse_for_ingest(path, source)
    assert err == "" and pf is not None
    return pf


def _symbols(pf: ParsedFile) -> dict[str, Any]:
    return {s.qualified_name: s for s in pf.symbols}


def test_detects_cs_as_csharp() -> None:
    assert detect_by_extension("a/B.cs") == detect_by_extension("a/B.CS") == "csharp"
    pf = _parse("src/Billing/Invoice.cs", INVOICE)
    assert pf.lang == "csharp" and pf.tree is not None
    # a dotted scope: the name gate reads the symbols as a script language's
    assert {qualified_name_class(s.qualified_name) for s in pf.symbols} == {"script"}
    root = parse_csharp("Program.cs", b"static void Log() { }\n").symbols
    assert [(s.qualified_name, qualified_name_class(s.qualified_name)) for s in root] == [
        ("root.Program::Log", "script")
    ]


def test_types_and_kinds() -> None:
    types = {
        (s.qualified_name, s.kind, s.signature)
        for s in _parse("src/Billing/Invoice.cs", INVOICE).symbols
        if s.kind != "function"
    }
    assert types == {
        ("src.Billing.Invoice::Invoice", "class", "class Invoice"),
        ("src.Billing.Invoice::LineItem", "class", "record LineItem"),
        ("src.Billing.Invoice::Point", "struct", "record struct Point"),
        ("src.Billing.Invoice::Money", "struct", "struct Money"),
        ("src.Billing.Invoice::IAuditable", "interface", "interface IAuditable"),
        ("src.Billing.Invoice::Status", "enum", "enum Status"),
        ("src.Billing.Invoice::Handler", "type", "delegate Handler"),
    }


def test_methods_ctors_operators_properties() -> None:
    pf = _parse("src/Billing/Invoice.cs", INVOICE)
    members = [
        (s.name, s.signature)
        for s in pf.symbols
        if s.kind == "function" and s.qualified_name.startswith("src.Billing.Invoice::Invoice::")
    ]
    assert members == [
        ("Doubled", "property"),  # an arrow property; the auto-property `Amount` is none
        ("this", "[int i]"),
        ("Invoice", "(Guid id)"),
        ("~Invoice", "()"),
        ("operator+", "(Invoice a, Invoice b)"),
        ("operator decimal", "(Invoice a)"),
        ("Total", "(int id)"),
        ("Total", "(string id)"),
        ("Subtotal", "()"),
        ("Audit", "()"),
    ]
    totals = [s for s in pf.symbols if s.name == "Total"]
    assert len({s.qualified_name for s in totals}) == 1 and len({s.id for s in totals}) == 2


def test_arity_explicit_interface_and_static_ctor_keep_ids_apart() -> None:
    src = b"""class Result { }
class Result<T> { }
delegate void Handler();
delegate void Handler<T>(T x);
class Bag<T> : IEnumerable<T>
{
    static Bag() { }
    public Bag() { }
    void Run(int x) { }
    void Run<U>(int x) { }
    public IEnumerator<T> GetEnumerator() => null;
    IEnumerator IEnumerable.GetEnumerator() => null;
    public int Size => 1;
    int ISized.Size => 2;
}
"""
    symbols = parse_csharp("src/Bag.cs", src).symbols
    assert [(s.name, s.signature) for s in symbols] == [
        ("Result", "class Result"),
        ("Result", "class Result<T>"),
        ("Handler", "delegate Handler"),
        ("Handler", "delegate Handler<T>"),
        ("Bag", "class Bag<T>"),
        ("Bag", "static ()"),
        ("Bag", "()"),
        ("Run", "(int x)"),
        ("Run", "<U>(int x)"),
        ("GetEnumerator", "()"),
        ("GetEnumerator", "IEnumerable.()"),
        ("Size", "property"),
        ("Size", "ISized.property"),
    ]
    assert len({s.id for s in symbols}) == len(symbols)


def test_file_scoped_and_block_namespaces_do_not_enter_qn() -> None:
    block = b"namespace Acme.Billing\n{\n    class Tax { void Apply() { } }\n}\n"
    scoped = b"namespace Acme.Billing;\nclass Tax { void Apply() { } }\n"
    for source in (block, scoped):
        names = [s.qualified_name for s in parse_csharp("src/Tax.cs", source).symbols]
        assert names == ["src.Tax::Tax", "src.Tax::Tax::Apply"]


def test_nested_and_local_functions_qn() -> None:
    src = b"""class Outer
{
    class Inner { void Run() { int Step(int n) => n; Step(1); } }
}
var x = 1;
static int Helper() => 2;
"""
    names = [(s.qualified_name, s.kind) for s in parse_csharp("Program.cs", src).symbols]
    assert names == [
        ("root.Program::Outer", "class"),
        ("root.Program::Outer::Inner", "class"),
        ("root.Program::Outer::Inner::Run", "function"),
        ("root.Program::Outer::Inner::Run::Step", "function"),
        ("root.Program::Helper", "function"),  # a local function of the top-level statements
    ]


def test_bodyless_interface_and_abstract_members() -> None:
    bodies = {
        s.qualified_name: s.has_body
        for s in _parse("src/Billing/Invoice.cs", INVOICE).symbols
        if s.name == "Audit" or s.name == "Subtotal"
    }
    assert bodies == {
        "src.Billing.Invoice::Invoice::Subtotal": True,
        "src.Billing.Invoice::Invoice::Audit": False,
        "src.Billing.Invoice::IAuditable::Audit": False,
    }


def test_doc_comment_and_return_type() -> None:
    pf = _parse("src/Billing/Invoice.cs", INVOICE)
    by_qn = _symbols(pf)
    invoice = by_qn["src.Billing.Invoice::Invoice"]
    assert invoice.doc_comment == "/// <summary>A bill.</summary>"
    total = next(s for s in pf.symbols if s.name == "Total")
    assert (total.doc_comment, total.return_type) == ("// The total.", "Task<decimal>")
    assert by_qn["src.Billing.Invoice::Invoice::Doubled"].return_type == "decimal"
    assert by_qn["src.Billing.Invoice::Invoice::Invoice"].return_type == ""
    # a top-level local function's comment run sits beside its `global_statement` wrapper
    program = b"""app.Run();

// Health probe
static string Health() => "ok";

/// <summary>Handles a code.</summary>
public delegate void Handler(int code);
"""
    pf = parse_csharp("Program.cs", program)
    assert not pf.tree.root_node.has_error
    assert {s.qualified_name: s.doc_comment for s in pf.symbols} == {
        "root.Program::Health": "// Health probe",
        "root.Program::Handler": "/// <summary>Handles a code.</summary>",
    }
    # the attribute lines are the declaration's: its span starts on them
    attributed = b"class C\n{\n    [HttpGet]\n    [Obsolete]\n    public void Get() { }\n}\n"
    get = next(s for s in parse_csharp("C.cs", attributed).symbols if s.name == "Get")
    assert (get.start_line, get.end_line) == (3, 5)


def test_same_file_call_binds_at_1() -> None:
    pf = _parse("src/Billing/Invoice.cs", INVOICE)
    assert (
        "calls",
        "src.Billing.Invoice::Invoice::Total",
        "src.Billing.Invoice::Invoice::Subtotal",
        1.0,
    ) in edge_rows(lane_edges(lang_csharp, pf))


def test_receiver_call_binds_repo_unique_at_0_6() -> None:
    invoice = _parse("src/Billing/Invoice.cs", INVOICE)
    controller = _parse(
        "src/Api/InvoicesController.cs",
        b"class InvoicesController\n{\n    decimal Get(Invoice invoice) => invoice.Subtotal();\n}\n",
    )
    repo = NameRepo(name_table(invoice))
    edges = asyncio.run(_lane_site_edges(repo, "o", "n", controller))  # type: ignore[arg-type]
    assert [(e.to_qualified_name, e.confidence, e.line) for e in edges] == [
        ("src.Billing.Invoice::Invoice::Subtotal", 0.6, 3)
    ]
    assert repo.asked == ["Subtotal"]


def test_ambiguous_names_bind_nothing() -> None:
    a = parse_csharp("src/A.cs", b"class A { void Save() { } }\n")
    b = parse_csharp("src/B.cs", b"class B { void Save() { } }\n")
    caller = parse_csharp("src/C.cs", b"class C { void Run(A x) { x.Save(); } }\n")
    assert lane_edges(lang_csharp, caller, a, b) == []
    # one file defining the name twice under two types is ambiguous within it too
    both = parse_csharp(
        "src/D.cs",
        b"class A { void Save() { } }\nclass B { void Save() { } void Go() { Save(); } }\n",
    )
    assert lane_edges(lang_csharp, both) == []


def test_new_binds_to_class_not_ctor() -> None:
    invoice = _parse("src/Billing/Invoice.cs", INVOICE)
    caller = parse_csharp(
        "src/Make.cs",
        b"class Make\n{\n    object Run() => new Invoice(1);\n"
        b"    object Run2() => new Acme.Billing.Invoice(2);\n"
        b"    object Run3() => new List<Invoice>();\n}\n",
    )
    assert {
        (e.from_qualified_name, e.to_qualified_name, e.confidence)
        for e in lane_edges(lang_csharp, caller, invoice)
    } == {
        ("src.Make::Make::Run", "src.Billing.Invoice::Invoice", 0.6),
        ("src.Make::Make::Run2", "src.Billing.Invoice::Invoice", 0.6),
    }


def test_base_list_inherits_class_and_interface() -> None:
    entity = parse_csharp("src/Entity.cs", b"abstract class Entity { }\n")
    clock = parse_csharp("src/Core/IClock.cs", b"interface IClock { }\n")
    pf = _parse("src/Billing/Invoice.cs", INVOICE)
    assert pf.inherits == [] and pf.includes == []
    inherits = {
        (e.from_qualified_name, e.to_qualified_name, e.confidence)
        for e in lane_edges(lang_csharp, pf, entity, clock)
        if e.edge_kind == "inherits"
    }
    assert inherits == {
        ("src.Billing.Invoice::Invoice", "src.Entity::Entity", 0.6),
        ("src.Billing.Invoice::Invoice", "src.Billing.Invoice::IAuditable", 1.0),
        ("src.Billing.Invoice::Invoice", "src.Core.IClock::IClock", 0.6),  # the last name
    }
    # a record's primary-constructor base and an interface's base interface
    more = parse_csharp(
        "src/More.cs",
        b"record Person(string N) : Entity(N);\ninterface IAudit : IClock { }\n",
    )
    assert {
        (e.from_qualified_name, e.to_qualified_name)
        for e in lane_edges(lang_csharp, more, entity, clock)
    } == {
        ("src.More::Person", "src.Entity::Entity"),
        ("src.More::IAudit", "src.Core.IClock::IClock"),
    }


def test_noise_names_only_on_this_or_base() -> None:
    src = b"""class Report
{
    public override string ToString() => "r";
    string Show(object x) { x.ToString(); ToString(); return this.ToString(); }
    string Again() => base.ToString();
    int Count() => 1;
    int Use(int[] xs) => xs.Count();
}
"""
    sites = reference_sites(parse_csharp("src/Report.cs", src))
    assert [(line, name, kind) for line, name, kind, _owner in sites] == [
        (4, "ToString", "call"),  # `this.ToString()`
        (5, "ToString", "call"),  # `base.ToString()`
    ]


def test_top_level_statements_bind_from_file_unit() -> None:
    src = b"""var app = Build(args);
Log("start");
app.Run();

static void Log(string m) { Write(m); }
static object Build(string[] a) => new object();
"""
    pf = parse_csharp("Program.cs", src)
    sites = reference_sites(pf)
    assert [(name, owner) for _line, name, _kind, owner in sites] == [
        ("Build", -1),
        ("Log", -1),
        ("Run", -1),
        ("Write", 0),
    ]
    edges = lane_edges(lang_csharp, pf)
    assert {(e.from_symbol_id, e.from_qualified_name, e.to_qualified_name) for e in edges} == {
        (file_symbol_id("Program.cs"), "Program.cs", "root.Program::Build"),
        (file_symbol_id("Program.cs"), "Program.cs", "root.Program::Log"),
    }


def test_generic_and_conditional_access_calls() -> None:
    src = b"""class Jobs
{
    T Run<T>() => default;
    void Save() { }
    void Go(Jobs x) { Run<int>(); x?.Save(); this.Run<string>(); }
}
"""
    pf = parse_csharp("src/Jobs.cs", src)
    assert [(n, k) for _l, n, k, _o in reference_sites(pf)] == [
        ("Run", "bare"),
        ("Save", "call"),
        ("Run", "call"),
    ]
    assert {e.to_qualified_name for e in lane_edges(lang_csharp, pf)} == {
        "src.Jobs::Jobs::Run",
        "src.Jobs::Jobs::Save",
    }


def test_no_includes_and_stamped_walker_adds_nothing() -> None:
    pf = _parse("src/Billing/Invoice.cs", INVOICE)
    assert pf.includes == [] and pf.inherits == []
    assert extract_edges_and_misses(pf, {}) == ([], [])


def test_span_chunks_one_per_method_and_leaf_types() -> None:
    pf = _parse("src/Billing/Invoice.cs", INVOICE)
    chunks, _prefixes, facets = _chunks_for(pf, pf.path, pf.source, 6000)
    assert facets == []
    units = [(c.scope.rsplit("::", 1)[-1], c.start_line) for c in chunks if c.kind == "function"]
    assert units == [
        ("Doubled", 8),
        ("this", 9),
        ("Invoice", 11),
        ("~Invoice", 12),
        ("operator+", 13),
        ("operator decimal", 14),
        ("Total", 16),  # its comment line rides it
        ("Total", 18),
        ("Subtotal", 19),
        # the class holds methods: it is no unit; the types after it hold none
        ("LineItem", 23),
        ("Point", 24),
        ("Money", 25),
        ("IAuditable", 26),
        ("Status", 27),
        ("Handler", 28),
    ]
    # the header runs to the class's doc comment: the class is no unit to take it
    header = next(c for c in chunks if c.kind == "file_header")
    assert (header.start_line, header.end_line) == (1, 4)
    # the auto-property and the abstract member are lines of the class, in `other` chunks
    others = "".join(c.content for c in chunks if c.kind == "other")
    assert "Amount { get; set; }" in others and "abstract void Audit();" in others
    lines = pf.source.decode().splitlines()
    covered = {i for c in chunks for i in range(c.start_line, c.end_line + 1)}
    assert {i + 1 for i, line in enumerate(lines) if line.strip()} <= covered


def test_truncated_file_does_not_raise() -> None:
    other = parse_csharp("src/Entity.cs", b"abstract class Entity { public void Validate() { } }\n")
    for end in range(0, len(INVOICE) + 1, 97):
        pf = parse_csharp("src/Billing/Invoice.cs", INVOICE[:end])
        lane_edges(lang_csharp, pf, other)
        _chunks_for(pf, pf.path, pf.source, 6000)


def test_facets_ride_symbols_for_a_route_file() -> None:
    src = b'[Route("api/[controller]")]\nclass InvoicesController { [HttpGet] void List() { } }\n'
    pf, err = parse_for_ingest("Api/InvoicesController.cs", src)
    assert pf is not None and not err
    _chunks, _prefixes, got = _chunks_for(pf, pf.path, pf.source, 6000)
    assert [(f.kind, f.name, f.line) for f in got] == [("http_route", "GET /api/invoices", 2)]
    assert _facets_ride_symbols(pf, pf.path, False, got)
    # a C# file that serves no route carries no facet rows
    plain, _ = parse_for_ingest("Billing/Invoice.cs", b"class Invoice { void Total() { } }\n")
    assert plain is not None
    _chunks, _prefixes, none = _chunks_for(plain, plain.path, plain.source, 6000)
    assert none == [] and not _facets_ride_symbols(plain, plain.path, False, none)


def test_a_facet_walk_that_raises_loses_only_the_facets(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(pf: ParsedFile) -> list[Any]:
        raise RecursionError("deep")

    monkeypatch.setattr(lang_csharp, "facets", broken)
    pf = parse_csharp("Api/A.cs", b'class A { [HttpGet("x")] void M() { } }\n')
    chunks, _prefixes, got = _chunks_for(pf, pf.path, pf.source, 6000)
    assert chunks and got == []
