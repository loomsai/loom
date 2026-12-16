"""The C++ parser's rows for a type defined inside a declaration and for `#elif` branches."""

from __future__ import annotations

from server.code.domain.extract.treesitter import parse_cpp

HEADER = b"""namespace ui
{
class Pool
{
public:
    /// The options of a pool.
    struct Options
    {
        int size = 0;
        void reset() { size = 0; }
    };
    class Inner
    {
        void go() {}
    };
    void add() {}
    virtual struct Result * make() = 0;
    typedef struct Slot
    {
        int id;
    } Slot;
#if defined(A)
    void a() {}
#elif defined(B)
    void b() {}
#endif
};

struct Stats
{
    void clear() {}
} stats;

class Forward;
}
"""


def test_a_nested_type_and_an_elif_branch_get_rows() -> None:
    """A class or struct defined in a class body, a variable declaration or a typedef is a
    row with its methods, and a method under `#elif` is one too: otherwise their lines
    read as the outer class's. A nested type's doc comment is the one above its
    declaration, a pure-virtual method returning an elaborated type keeps its row, and a
    forward declaration stays no row."""
    symbols = parse_cpp("pool.h", HEADER).symbols
    rows = {(s.kind, s.qualified_name, s.start_line, s.end_line) for s in symbols}
    assert rows == {
        ("class", "ui::Pool", 3, 27),
        ("struct", "ui::Pool::Options", 7, 11),
        ("function", "ui::Pool::Options::reset", 10, 10),
        ("class", "ui::Pool::Inner", 12, 15),
        ("function", "ui::Pool::Inner::go", 14, 14),
        ("function", "ui::Pool::add", 16, 16),
        ("function", "ui::Pool::make", 17, 17),
        ("struct", "ui::Pool::Slot", 18, 21),
        ("function", "ui::Pool::a", 23, 23),
        ("function", "ui::Pool::b", 25, 25),
        ("struct", "ui::Stats", 29, 32),
        ("function", "ui::Stats::clear", 31, 31),
    }
    docs = {s.qualified_name: s.doc_comment for s in symbols}
    assert docs["ui::Pool::Options"] == "/// The options of a pool."


def test_a_union_is_a_struct_row() -> None:
    """A union, nested in a class or not, is a struct row with its methods: a line of its
    body is no member of the class around it."""
    source = (
        b"class Cell\n{\n    union Storage\n    {\n        int i;\n"
        b"        void set(int v) { i = v; }\n    };\n};\nunion Bits\n{\n    int a;\n};\n"
    )
    rows = {(s.kind, s.qualified_name) for s in parse_cpp("cell.h", source).symbols}
    assert rows == {
        ("class", "Cell"),
        ("struct", "Cell::Storage"),
        ("function", "Cell::Storage::set"),
        ("struct", "Bits"),
    }


def test_a_method_under_elifdef_gets_a_row() -> None:
    source = b"class Cell\n{\n#ifdef A\n    void a() {}\n#elifdef B\n    void b() {}\n#endif\n};\n"
    rows = {s.qualified_name for s in parse_cpp("cell.h", source).symbols}
    assert rows == {"Cell", "Cell::a", "Cell::b"}


def test_a_friend_defined_in_a_class_body_is_a_function_of_the_namespace() -> None:
    """A hidden friend has a row in the namespace around its class, not in the class:
    it is no member, and its body lines are its own."""
    source = (
        b"namespace ui\n{\nclass W\n{\n    friend bool operator==(const W & a, const W & b)"
        b" { return true; }\n    template <class T> friend void touch(T & t) {}\n"
        b"    friend class X;\n    void f() {}\n};\n}\n"
    )
    rows = {(s.qualified_name, s.start_line) for s in parse_cpp("w.h", source).symbols}
    assert rows == {("ui::W", 3), ("ui::operator==", 5), ("ui::touch", 6), ("ui::W::f", 8)}
