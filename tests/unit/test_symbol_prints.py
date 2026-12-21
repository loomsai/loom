"""A definition's prints read from its lines where its language has no tree-sitter grammar
here (`symbol_prints`): a comment or a reindent leaves every print but the text's own; a
child's body edit leaves the container's own print; a field, a member or a child's head
changed moves it, and a child renamed or given another head moves the members print too.

A defect these fail on: a comment marker inside a string read as a comment, a rename read
as a change of the head, a head read from an attribute or from a name or a bracket quoted
in one, cut inside a wrapped parameter list or run into an expression body, a SQL
function's head cut before its parameters, a child's body counted in its container's own print,
a child of a child counted as the container's, or a comment that shifts the lines after
it."""

from __future__ import annotations

import pytest

from server.code.app.memory_links import file_at
from server.code.domain.anchor import language
from server.code.domain.anchor_state import fingerprint
from server.code.domain.extract.lang_detect import LANG_BY_EXTENSION
from server.code.domain.symbol_prints import (
    PRINTS_VERSION,
    Prints,
    clean,
    clean_lines,
    symbol_prints,
)

_SQL = "CREATE TABLE orders (\n  id INT, -- the key\n  total DECIMAL(10,2)\n);\n"
_PROTO = (
    'syntax = "proto3";\n\nmessage Order {\n  // the key\n  int64 id = 1;\n'
    "  string note = 2;\n  message Line {\n    int32 qty = 1;\n  }\n}\n"
)
_PRISMA = (
    "model User {\n  id    Int    @id // the key\n  email String @unique\n"
    '  site  String @default("http://example.com")\n}\n'
)
_GRAPHQL = (
    'type Order {\n  # the key\n  id: ID!\n  total: Float @deprecated(reason: "use # cents")\n}\n'
    "\ntype Query {\n  order(id: ID!): Order\n}\n"
)
_THRIFT = (
    "struct Order {\n  1: i64 id, # the key\n  2: string note // free text\n}\n\n"
    "service Orders {\n  Order get(1: i64 id)\n}\n"
)
_CSHARP = (
    "public class Account {\n    // the id\n    public int Id { get; set; }\n"
    '    public string Site { get; set; } = "http://example.com";\n'
    "    public void Close(string reason) {\n        closed = true;\n    }\n}\n"
)
# a method under an attribute over two lines, a wrapped parameter list, an expression body
_CONTROLLER = (
    'public class Orders {\n    [HttpGet(\n        "{id}")]\n    public Order Get(int id) {\n'
    "        return Find(id);\n    }\n    public Order Create(\n        OrderDto dto,\n"
    "        CancellationToken ct)\n    {\n        return null;\n    }\n"
    "    public int Total() => a + b;\n}\n"
)
_KOTLIN = (
    "class Account(val id: Long) {\n    // closes it\n    fun close(reason: String) {\n"
    "        closed = true\n    }\n\n    @Throws(IOException::class)\n    fun total() = a + b\n}\n"
)
_RUBY = (
    "class Account\n  # closes it\n  def close(reason)\n    @closed = true\n  end\n\n"
    "=begin\nkept for audits\n=end\nend\n"
)
_MARKDOWN = "# Billing\n\nHow we bill.\n\n## Orders\n\nAn order is <!-- a note --> a request.\n"
# `=` before the parameter list binds the function, after it would start a body
_LUA = "local M = {}\nM.total = function(a, b)\n  return a + b\nend\nreturn M\n"
_DBT = (
    "{{ config(materialized='table') }}\n{# the daily rollup #}\nselect id, total\n"
    "from {{ ref('raw_orders') }}\n"
)
# an annotation that quotes the name of the function under it, a default that quotes a bracket
_ROUTE = (
    'class Orders {\n    @GetMapping("/orders")\n'
    '    fun orders(status: String = "(open"): List<Order> {\n'
    "        return find(status)\n    }\n}\n"
)
# a SQL function with one parameter a line, and a ClickHouse one, whose parameters follow `AS`
_SQL_FUNCTION = (
    "CREATE OR REPLACE FUNCTION add_tax(\n  amount NUMERIC,\n  rate NUMERIC\n)"
    " RETURNS NUMERIC AS $$\n  SELECT amount * (1 + rate);\n$$ LANGUAGE sql;\n"
)
_CH_FUNCTION = "CREATE FUNCTION linear_equation AS (x, k, b) -> k * x + b;\n"

# path -> (the definition's qualified name, its file)
_FILES = {
    "db/schema.sql": ("db.schema::orders", _SQL),
    "a.proto": ("a::Order", _PROTO),
    "s.prisma": ("s::User", _PRISMA),
    "s.graphql": ("s::Order", _GRAPHQL),
    "q.graphql": ("q::Query", _GRAPHQL),
    "s.thrift": ("s.thrift::Orders", _THRIFT),
    "t.thrift": ("t.thrift::Order", _THRIFT),
    "A.cs": ("root.A::Account", _CSHARP),
    "O.cs": ("root.O::Orders", _CONTROLLER),
    "G.cs": ("root.G::Orders::Get", _CONTROLLER),
    "A.kt": ("root.A::Account", _KOTLIN),
    "a.rb": ("root.a::Account", _RUBY),
    "a.md": ("a::Billing", _MARKDOWN),
    "a.lua": ("a::M.total", _LUA),
    "models/orders.sql": ("models.orders::orders", _DBT),
    "R.kt": ("root.R::Orders", _ROUTE),
    "RO.kt": ("root.RO::Orders::orders", _ROUTE),
    "db/tax.sql": ("db.tax::add_tax", _SQL_FUNCTION),
    "db/ch.sql": ("db.ch::linear_equation", _CH_FUNCTION),
}
_TEXT = {"body"}  # a comment or a reindent: the text as written only
_BODY = {"body", "doc_blind"}  # a child's body
_OWN = {"body", "doc_blind", "own"}  # a field, or a line of the container's own
_CHILD = {"body", "doc_blind", "own", "members_sig"}  # a child renamed or its head changed


@pytest.fixture(autouse=True)
def _sql_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    """A SQL file's tables and their columns are definitions only with these on."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    monkeypatch.setattr(settings, "code_sql_column_lineage", True)


def _prints(path: str, src: str, name: str = "") -> Prints:
    fa = file_at(path, src.encode())
    (d,) = [d for d in fa.defs if d.qualified_name == (name or _FILES[path][0])]
    return symbol_prints(d, fa.defs, fa.lines, language(path))


def _moved(path: str, old: str, new: str, *, renamed: str = "") -> set[str]:
    src = _FILES[path][1]
    assert old in src
    was, now = _prints(path, src), _prints(path, src.replace(old, new), renamed)
    return {f for f in Prints._fields if getattr(was, f) != getattr(now, f)}


# (path, text replaced, its replacement, the prints the edit moves)
_EDITS = [
    # a comment edited, added or removed, and a reindent
    ("db/schema.sql", "-- the key", "-- the order's key", _TEXT),
    ("db/schema.sql", "  id INT,", "      id    INT,", _TEXT),
    ("a.proto", "  // the key\n", "", _TEXT),
    ("a.proto", "int64 id = 1;", "int64 id = 1; /* stable */", _TEXT),
    ("s.prisma", "@id // the key", "@id // the primary key", _TEXT),
    ("s.prisma", "  email String @unique", "  email    String    @unique", _TEXT),
    ("s.graphql", "  # the key\n", "", _TEXT),
    ("t.thrift", "# the key", "# the order's key", _TEXT),
    ("t.thrift", "// free text", "// any text", _TEXT),
    ("A.cs", "    // the id\n", "    /* the id,\n       stable */\n", _TEXT),
    ("A.kt", "    // closes it\n", "", _TEXT),
    ("a.rb", "  # closes it\n", "  # closes it for good\n", _TEXT),
    ("a.rb", "kept for audits", "kept for audits and exports", _TEXT),
    ("a.md", "How we bill.", "How   we\nbill.", _TEXT),
    ("models/orders.sql", "the daily rollup", "the rollup by day", _TEXT),
    ("O.cs", "        OrderDto dto,", "            OrderDto dto,", _TEXT),
    # a comment marker inside a string is text
    ("s.prisma", "http://example.com", "http://example.org", _OWN),
    ("s.graphql", "use # cents", "use # pennies", _OWN),
    ("A.cs", "http://example.com", "http://example.org", _OWN),
    # a child's body edited: the container's own print keeps
    ("a.proto", "int32 qty = 1;", "int64 qty = 1;", _BODY),
    ("A.cs", "closed = true;", "closed = reason != null;", _BODY),
    ("A.kt", "closed = true", "closed = reason.isNotEmpty()", _BODY),
    ("a.rb", "@closed = true", "@closed = reason", _BODY),
    ("a.md", "An order is", "An order was", _BODY),
    # an expression body on its head's line
    ("O.cs", "=> a + b;", "=> a + b + c;", _BODY),
    ("A.kt", "= a + b", "= a + b + c", _BODY),
    # a field or a line of the container's own added, removed or retyped
    ("a.proto", "int64 id = 1;", "string id = 1;", _OWN),
    ("a.proto", "  string note = 2;\n", "", _OWN),
    ("s.prisma", "email String", "email Int", _OWN),
    ("s.prisma", "  email String @unique\n", "  email String @unique\n  age Int\n", _OWN),
    ("s.graphql", "total: Float", "total: Int", _OWN),
    ("t.thrift", "2: string note", "2: binary note", _OWN),
    ("A.cs", "public int Id", "public long Id", _OWN),
    ("a.md", "How we bill.", "How we bill and refund.", _OWN),
    # the head changed
    ("A.kt", "val id: Long", "val id: String", _OWN | {"sig"}),
    ("A.cs", "class Account {", "class Account : Entity {", _OWN | {"sig"}),
    # a method's head runs past its attributes and through its wrapped parameters
    ("G.cs", "Get(int id)", "Get(int id, bool fresh)", _OWN | {"sig"}),
    ("G.cs", "HttpGet(", "HttpPost(", _OWN | {"sig"}),
    ("G.cs", "return Find(id);", "return Find(id, true);", _OWN),
    ("a.lua", "function(a, b)", "function(a, b, c)", _OWN | {"sig"}),
    ("a.lua", "return a + b", "return a - b", _OWN),
    # a child added, renamed or given another head
    ("db/schema.sql", "DECIMAL(10,2)", "DECIMAL(12,2)", _CHILD),
    ("db/schema.sql", "  id INT,", "  id INT,\n  placed DATE,", _CHILD),
    ("a.proto", "message Line {", "message Item {", _CHILD),
    ("q.graphql", "order(id: ID!)", "orders(id: ID!)", _CHILD),
    ("s.thrift", "get(1: i64 id)", "get(1: i64 id, 2: bool fresh)", _CHILD),
    ("A.cs", "void Close(string reason)", "void Shut(string reason)", _CHILD),
    ("A.kt", "close(reason: String)", "close(reason: String, at: Long)", _CHILD),
    ("A.kt", "fun total()", "fun total(tax: Int)", _CHILD),
    ("O.cs", "Get(int id)", "Get(int id, bool fresh)", _CHILD),
    ("O.cs", "CancellationToken ct)", "CancellationToken ct, int page)", _CHILD),
    ("a.rb", "def close(reason)", "def close(reason, at)", _CHILD),
    ("a.md", "## Orders", "## Purchase orders", _CHILD),
    # an annotation quoting the function's name is not the line naming it, and a bracket
    # quoted in a parameter's default opens nothing
    ("RO.kt", '"(open")', '"(open", page: Int)', _OWN | {"sig"}),
    ("RO.kt", "List<Order>", "Page<Order>", _OWN | {"sig"}),
    ("RO.kt", '"/orders"', '"/purchases"', _OWN | {"sig"}),
    ("R.kt", '"(open")', '"(open", page: Int)', _CHILD),
    ("R.kt", "return find(status)", "return find(status, 1)", _BODY),
    # a SQL function's head runs through its parameters and what it returns
    ("db/tax.sql", "  rate NUMERIC\n", "  rate NUMERIC,\n  region TEXT\n", _OWN | {"sig"}),
    ("db/tax.sql", "RETURNS NUMERIC", "RETURNS DECIMAL", _OWN | {"sig"}),
    ("db/tax.sql", "(1 + rate)", "(1 + rate / 100)", _OWN),
    ("db/tax.sql", "  amount NUMERIC,", "  amount NUMERIC, -- before tax", _TEXT),
    ("db/ch.sql", "(x, k, b)", "(x, k, b, c)", _OWN | {"sig"}),
    ("db/ch.sql", "k * x + b", "k * x - b", _OWN),
]


@pytest.mark.parametrize(("path", "old", "new", "moved"), _EDITS)
def test_each_print_moves_only_with_what_it_prints(
    path: str, old: str, new: str, moved: set[str]
) -> None:
    assert _moved(path, old, new) == moved


@pytest.mark.parametrize(
    ("path", "old", "new", "renamed"),
    [
        ("db/schema.sql", "TABLE orders", "TABLE purchases", "db.schema::purchases"),
        ("a.proto", "message Order", "message Purchase", "a::Purchase"),
        ("A.cs", "class Account", "class Ledger", "root.A::Ledger"),
        ("a.rb", "class Account", "class Ledger", "root.a::Ledger"),
    ],
)
def test_a_rename_keeps_the_head_print(path: str, old: str, new: str, renamed: str) -> None:
    """A rename is the follow's Renamed, never a change of the head."""
    assert "sig" not in _moved(path, old, new, renamed=renamed)


def test_a_lane_without_a_comment_syntax_moves_its_text_on_a_comment_edit() -> None:
    """Markdown has no comment syntax here: an HTML comment in a section is its text."""
    was = _prints("a.md", _MARKDOWN, "a::Billing::Orders")
    now = _prints("a.md", _MARKDOWN.replace("a note", "the note"), "a::Billing::Orders")
    assert (was.sig, was.members_sig) == (now.sig, now.members_sig)
    assert was.doc_blind != now.doc_blind


def test_a_comment_over_several_lines_keeps_each_child_at_its_line() -> None:
    """A blanked comment keeps the line breaks it held, so the container's own text still
    writes the child where it is."""
    src = _FILES["A.cs"][1]
    commented = src.replace(
        "    public void", "    /* one\n       two\n       three */\n    public void"
    )
    was, now = _prints("A.cs", src), _prints("A.cs", commented)
    assert (was.own, was.members_sig) == (now.own, now.members_sig)


def test_a_child_of_a_child_is_not_the_containers() -> None:
    """A nested type's own fields and children belong to it: renaming a child of the
    nested message leaves the outer message's members print."""
    src = _PROTO.replace("    int32 qty = 1;\n", "    message Unit {\n      int32 n = 1;\n    }\n")
    was = _prints("a.proto", src)
    now = _prints("a.proto", src.replace("message Unit", "message Measure"))
    assert was.members_sig == now.members_sig
    assert was.doc_blind != now.doc_blind


def test_a_table_and_its_statement_are_not_each_others_children() -> None:
    """The index writes a SQL table and its statement over the same lines: neither is the
    other's child, and a one-line table has no children."""
    one_line = "CREATE TABLE orders (id INT);\n"
    fa = file_at("db/one.sql", one_line.encode())
    (table,) = [d for d in fa.defs if d.kind == "table"]
    assert symbol_prints(table, fa.defs, fa.lines, "sql").members_sig == ""


@pytest.mark.parametrize(
    ("text", "lang", "cleaned"),
    [
        ("x = 'a -- b' -- c", "sql", "x = 'a -- b'"),
        ('x = "a // b" // c', "csharp", 'x = "a // b"'),
        ("x = 'a # b' # c", "ruby", "x = 'a # b'"),
        # a stray quote ends at its line, and hides no comment after it
        ("it's\n-- c\nx", "sql", "it's x"),
        ("a /* b\n c", "sql", "a"),  # an unclosed block runs to the end
        ("a=begin_at\n=begin\nnote\n=end\nb", "ruby", "a=begin_at b"),
        ("select a {# note #} from t -- c", "sql", "select a from t"),
        ("#[ORM\\Column(type: 'string')] # mapped", "php", "#[ORM\\Column(type: 'string')]"),
        ("echo $# ${#items} # count", "shell", "echo $# ${#items}"),
        ("x --[[ a\n b ]] y -- c", "lua", "x y"),
        ("x' = x + 1 \\* step (* no block\n(* a\n b *) y", "tla", "x' = x + 1 y"),
        ("a {{/* note */}} b {{- /* note */ -}}", "gotemplate", "a }} b -}}"),
        ("<p>a</p> <!-- note --> // c\n/* d */ e", "vue", "<p>a</p> e"),
        ("key: 1 # note", "config", "key: 1"),
        ("a  <!-- b -->\n\tc", "doc", "a <!-- b --> c"),  # no comment syntax: whitespace
    ],
)
def test_clean_drops_comments_and_keeps_strings(text: str, lang: str, cleaned: str) -> None:
    assert clean(text, lang) == cleaned


def test_clean_lines_blanks_each_line_a_block_comment_spans() -> None:
    text = "a = 1; /* b\n c = 2;\n */ d = 3; // e\n'/* f'"
    assert clean_lines(text, "csharp") == ["a = 1;", "", "d = 3;", "'/* f'"]


def test_has_grammar_is_true_for_exactly_the_tree_sitter_languages() -> None:
    from server.code.domain.declaration import _GRAMMARS, has_grammar

    paths = [f"m{ext}" for ext in LANG_BY_EXTENSION] + ["m.py", "m.cpp", "m.h", "m.sql", "m.md"]
    assert (
        {language(p) for p in paths if has_grammar(p)}
        == set(_GRAMMARS)
        == {
            "python",
            "cpp",
            "typescript",
            "javascript",
            "go",
            "java",
            "rust",
        }
    )
    assert not has_grammar("notes.txt")


# Every print of each file above and of each of its edits, under `PRINTS_VERSION`
_PINNED = {
    "A.cs": "f5b3685557d24fda",
    "A.kt": "8d043716e325759a",
    "G.cs": "119728a4791dab15",
    "O.cs": "e95d860b2c32e259",
    "R.kt": "d8b7df1308eaa4ea",
    "RO.kt": "da4978726c166bc3",
    "a.lua": "e1e3a61d1b4d1344",
    "a.md": "f6ab42aef5499d43",
    "a.proto": "8f832428864e8fa4",
    "a.rb": "b21254c54b7ab35e",
    "db/ch.sql": "f7d3df97b0e2871c",
    "db/schema.sql": "e5cd68cac57110da",
    "db/tax.sql": "c0235f912ae57b6a",
    "models/orders.sql": "b9fa72774adca872",
    "q.graphql": "edc9399748a102f6",
    "s.graphql": "4967506d48805026",
    "s.prisma": "6f0533e896085e52",
    "s.thrift": "a19d18392ea9f788",
    "t.thrift": "7c617101109b4893",
}


@pytest.mark.parametrize("path", sorted(_FILES))
def test_the_prints_change_only_with_prints_version(path: str) -> None:
    """Prints stored under one `PRINTS_VERSION` are compared with prints taken under
    the same rules: a print that moves here ships with a `PRINTS_VERSION` bump, so what
    was stored is printed again."""
    src = _FILES[path][1]
    texts = [src, *(src.replace(old, new) for p, old, new, _ in _EDITS if p == path)]
    pinned = fingerprint([v for text in texts for v in _prints(path, text)])[:16]
    assert (PRINTS_VERSION, pinned) == (1, _PINNED.get(path)), (
        "symbol prints changed: bump PRINTS_VERSION in server/code/domain/symbol_prints.py"
        " and re-pin"
    )
