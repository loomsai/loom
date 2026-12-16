"""Pass A over Python: each occurrence of a searched name gets its role, the scope its
lookup starts in and the variable it resolves to, by Python's own scoping rules."""

from __future__ import annotations

import pytest

from server.code.domain.declaration import parser_for
from server.code.domain.rename.facts import (
    ROOT_FREE,
    ROOT_UNREAD,
    FileFacts,
    failed_facts,
    file_facts,
)
from server.code.domain.rename.limits import MAX_RECEIVER_ROOTS

pytest.importorskip("tree_sitter_python")


def _facts(source: str, *names: str, path: str = "pkg/m.py") -> FileFacts:
    data = source.encode()
    return file_facts(path, "blob", "python", data, parser_for("python").parse(data), names)


def _where(ff: FileFacts, var: int) -> str:
    """The scope a variable binds in, as `kind:owner`; `free` for no variable."""
    if var < 0:
        return "free"
    scope = ff.scopes[ff.variables[var].scope]
    return f"{scope.kind}:{scope.owner}"


def _occs(source: str, name: str = "Foo") -> list[tuple[int, int, str, str]]:
    """(line, col, role, where its variable binds) of every occurrence of `name`."""
    ff = _facts(source, name, "Bar")
    return [(o.line, o.col, o.role, _where(ff, o.var)) for o in ff.occs if o.name == name]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # a def's name, decorators, defaults, annotations and a class's bases are read
        # outside the scope the def or class opens; its parameters bind inside
        (
            "@Foo\ndef f(Foo, a: Foo = Foo) -> Foo:\n    return Foo\n",
            [
                (1, 1, "ref", "free"),
                (2, 6, "decl", "function:f"),
                (2, 14, "ref", "free"),
                (2, 20, "ref", "free"),
                (2, 28, "ref", "free"),
                (3, 11, "ref", "function:f"),
            ],
        ),
        (
            "class Foo(Foo):\n    def Foo(self):\n        return Foo\n",
            [
                (1, 6, "decl", "module:"),
                (1, 10, "ref", "free"),  # the bases run before the class statement binds
                (2, 8, "decl", "class:Foo"),
                (3, 15, "ref", "module:"),  # methods skip the class scope
            ],
        ),
        # a comprehension binds its targets; its first iterable is read outside it
        (
            "Foo = 1\ndef f():\n    return [Foo for Foo in Foo]\n",
            [
                (1, 0, "decl", "module:"),
                (3, 12, "ref", "comprehension:"),
                (3, 20, "decl", "comprehension:"),
                (3, 27, "ref", "module:"),
            ],
        ),
        # a walrus in a comprehension binds in the function around it
        (
            "def f(xs):\n    [y for y in xs if (Foo := y)]\n    return Foo\n",
            [(2, 23, "decl", "function:f"), (3, 11, "ref", "function:f")],
        ),
        # `global` and `nonlocal` move a binding out of the function
        (
            "def f():\n    global Foo\n    Foo = 1\n",
            [(2, 11, "ref", "module:"), (3, 4, "decl", "module:")],
        ),
        (
            "def f():\n    Foo = 0\n    def g():\n        nonlocal Foo\n        Foo += 1\n",
            [
                (2, 4, "decl", "function:f"),
                (4, 17, "ref", "function:f"),
                (5, 8, "decl", "function:f"),
            ],
        ),
        # any binding in a function makes the name local to all of it
        (
            "Foo = 1\ndef f():\n    print(Foo)\n    Foo = 2\n",
            [
                (1, 0, "decl", "module:"),
                (3, 10, "ref", "function:f"),
                (4, 4, "decl", "function:f"),
            ],
        ),
        # a class body reads by position: before its own binding, the module's
        (
            "from m import Foo\nclass C:\n    x = Foo()\n    Foo = 1\n    y = Foo\n",
            [
                (1, 14, "decl", "module:"),
                (3, 8, "ref", "module:"),
                (4, 4, "decl", "class:C"),
                (5, 8, "ref", "class:C"),
            ],
        ),
        # a class body runs with its statement, nested class bodies too, so it reads the
        # module's bindings made before it; a method reads any, as it runs when called
        (
            "from m import *\nclass C:\n    x = Foo\n    class D:\n        y = Foo\n"
            "    def f(self):\n        return Foo\nFoo = 1\n",
            [
                (3, 8, "ref", "free"),
                (5, 12, "ref", "free"),
                (7, 15, "ref", "module:"),
                (8, 0, "decl", "module:"),
            ],
        ),
        # a statement's own reads run before its binding takes effect
        (
            "Foo = 1\nclass C:\n    Foo = Foo\n",
            [(1, 0, "decl", "module:"), (3, 4, "decl", "class:C"), (3, 10, "ref", "module:")],
        ),
        ("from m import *\nFoo = wrap(Foo)\n", [(2, 0, "decl", "module:"), (2, 11, "ref", "free")]),
        ("for Foo in Foo: pass\n", [(1, 4, "decl", "module:"), (1, 11, "ref", "free")]),
        (
            "with Foo() as Foo: Foo\n",
            [(1, 5, "ref", "free"), (1, 14, "decl", "module:"), (1, 19, "ref", "module:")],
        ),
        (
            "(Foo := Foo)\nFoo\n",
            [(1, 1, "decl", "module:"), (1, 8, "ref", "free"), (2, 0, "ref", "module:")],
        ),
        # a module body reads by position too; a function reads any module binding
        (
            "print(Foo)\ndef f():\n    return Foo\nFoo = 1\n",
            [
                (1, 6, "ref", "free"),
                (3, 11, "ref", "module:"),
                (4, 0, "decl", "module:"),
            ],
        ),
        # a list, set or dict comprehension runs with its statement, so in a class or
        # module body it reads the bindings made before it; a generator runs when iterated
        (
            "from pkg.models import *\nxs = [Foo() for _ in y]\ng = (Foo() for _ in y)\n"
            "class C:\n    zs = {Foo: 1 for _ in y}\nFoo = None\n",
            [
                (2, 6, "ref", "free"),
                (3, 5, "ref", "module:"),
                (5, 10, "ref", "free"),
                (6, 0, "decl", "module:"),
            ],
        ),
        # a def's or class's type parameters bind in an annotation scope, which its
        # annotations, bases and body read; its defaults and decorators run outside it
        (
            "Foo = 1\n@Foo\ndef f[Foo](x: Foo, y=Foo) -> Foo:\n    return Foo\n",
            [
                (1, 0, "decl", "module:"),
                (2, 1, "ref", "module:"),
                (3, 6, "decl", "annotation:"),
                (3, 14, "ref", "annotation:"),
                (3, 21, "ref", "module:"),
                (3, 29, "ref", "annotation:"),
                (4, 11, "ref", "annotation:"),
            ],
        ),
        (
            "Foo = 1\nclass Box[Foo](Base[Foo]):\n    x = Foo\n"
            "    def m(self, a: Foo): return Foo\n",
            [
                (1, 0, "decl", "module:"),
                (2, 10, "decl", "annotation:"),
                (2, 20, "ref", "annotation:"),
                (3, 8, "ref", "annotation:"),
                (4, 19, "ref", "annotation:"),
                (4, 32, "ref", "annotation:"),
            ],
        ),
        # an annotation scope directly in a class body reads the class's bindings; a type
        # alias statement is the annotation scope of its parameters and value
        (
            "Foo = 1\nclass C:\n    Foo = 2\n    def m[T: Foo](self, x: Foo) -> T: ...\n"
            "type A[Foo] = list[Foo]\ntype B = Foo\n",
            [
                (1, 0, "decl", "module:"),
                (3, 4, "decl", "class:C"),
                (4, 13, "ref", "class:C"),
                (4, 27, "ref", "class:C"),
                (5, 7, "decl", "annotation:"),
                (5, 19, "ref", "annotation:"),
                (6, 9, "ref", "module:"),
            ],
        ),
        (
            "def f[Foo: int](): ...\ndef g[*Foo](): ...\ndef h[**Foo](): ...\n",
            [
                (1, 6, "decl", "annotation:"),
                (2, 7, "decl", "annotation:"),
                (3, 8, "decl", "annotation:"),
            ],
        ),
        # an annotation is evaluated late or never (`from __future__ import annotations`),
        # so it reads a binding further down
        (
            "def f(a: Foo) -> Foo: ...\nx: Foo\nclass Foo: ...\n",
            [
                (1, 9, "ref", "module:"),
                (1, 17, "ref", "module:"),
                (2, 3, "ref", "module:"),
                (3, 6, "decl", "module:"),
            ],
        ),
        # bindings of every other statement
        (
            "for Foo in x: pass\nwith a as Foo: pass\ntry:\n    pass\n"
            "except E as Foo:\n    pass\ndel Foo\n",
            [
                (1, 4, "decl", "module:"),
                (2, 10, "decl", "module:"),
                (5, 12, "decl", "module:"),
                (7, 4, "decl", "module:"),
            ],
        ),
        (
            "match v:\n    case [Foo, *rest]: pass\n    case P(Foo=x): pass\n"
            "    case Color.Foo: pass\n",
            [
                (2, 10, "decl", "module:"),
                (3, 11, "kwarg", "free"),
                (4, 15, "member", "free"),
            ],
        ),
    ],
)
def test_each_occurrence_has_its_role_and_scope(
    source: str, expected: list[tuple[int, int, str, str]]
) -> None:
    assert _occs(source) == expected


def test_imports_bind_their_local_names_with_their_modules() -> None:
    ff = _facts(
        "import Foo.b\nimport a.Foo as c\nfrom .m import Foo as y, z\nfrom m import Foo\n",
        "Foo",
        "y",
        "c",
    )
    rows = [(o.line, o.role, o.spec) for o in ff.occs if o.name == "Foo"]
    assert rows == [
        (1, "decl", ""),
        (2, "import_spec", ""),
        (3, "import_spec", ".m"),
        (4, "decl", ""),
    ]
    # each import keeps its own module and binding token: `Foo` is bound twice, from two
    # modules
    imports = {v.name: (v.kinds, v.imports) for v in ff.variables}
    assert imports == {
        "Foo": (
            ("import", "from_import"),
            (("import", "Foo.b", "", 0), ("from_import", "m", "Foo", 5)),
        ),
        "c": (("import_alias",), (("import_alias", "a.Foo", "", 2),)),
        "y": (("import_alias",), (("import_alias", ".m", "Foo", 4),)),
    }


def test_a_global_statement_moves_a_receiver_roots_import_to_the_module() -> None:
    ff = _facts(
        "pm = None\ndef init():\n    global pm\n    import pkg.models as pm\npm.Foo\n", "Foo"
    )
    (pm,) = ff.variables
    assert (pm.scope, pm.kinds, pm.imports) == (
        0,
        ("assign", "import_alias"),
        (("import_alias", "pkg.models", "", 1),),
    )
    assert [o.receiver_var for o in ff.occs if o.role == "member"] == [pm.id]


def test_a_name_searched_twice_is_found_once() -> None:
    ff = _facts("class Foo:\n    def Foo(self): pass\n", "Foo", "Bar", "Foo")
    assert ff.names == ("Foo", "Bar")
    assert [(o.line, o.col) for o in ff.occs] == [(1, 6), (2, 8)]


def test_strings_name_the_name_by_where_they_stand() -> None:
    ff = _facts(
        '__all__ = ["Foo"]\n'
        'patch("pkg.models.Foo")\n'
        'def f(x: "Foo", y: "list[Foo]"): pass\n'
        'getattr(o, "Foo"); globals()["Foo"]\n'
        '@pytest.mark.usefixtures("Foo")\ndef test(): pass\n'
        'pytestmark = pytest.mark.usefixtures("Foo")\n'
        's = f"{Foo} and Foo"  # Foo\n'
        'class C:\n    __slots__ = ("Foo",)\n',
        "Foo",
    )
    rows = [(o.line, o.role, o.call_name, o.spec) for o in ff.occs]
    assert rows == [
        (1, "all_entry", "", ""),
        (2, "string_dotted", "patch", "pkg.models"),
        (3, "string_annotation", "", "Foo"),
        (3, "string_annotation", "", "list[Foo]"),
        (4, "string_exact", "getattr", ""),
        (4, "string_exact", "globals", ""),
        (5, "fixture_mark", "pytest.mark.usefixtures", ""),
        (7, "fixture_mark", "pytest.mark.usefixtures", ""),
        (8, "ref", "", ""),  # an f-string's interpolation is code
        (8, "string", "", ""),
        (8, "comment", "", ""),
        (10, "string_exact", "__slots__", ""),  # a class body's list of its attributes
    ]


def test_each_way_a_module_level_statement_adds_to_all_is_an_entry() -> None:
    ff = _facts(
        '__all__ = ["Foo"] + sub.__all__\n'
        '__all__ += ("Foo",)\n'
        '__all__: list[str] = (["Foo"] if X else [])\n'
        '__all__.extend(["Foo"])\n'
        '__all__.append("Foo")\n'
        '__all__.insert(0, "Foo")\n'
        'names.append("Foo")\n'
        'def f():\n    __all__.append("Foo")\n',
        "Foo",
    )
    assert [(o.line, o.role) for o in ff.occs] == [
        *((n, "all_entry") for n in range(1, 7)),
        (7, "string_exact"),
        (9, "string_exact"),  # a function's own `__all__`
    ]


def test_the_first_argument_of_a_call_that_makes_a_type_names_it() -> None:
    ff = _facts(
        'Foo = namedtuple("Foo", "Foo bar")\n'
        'Foo = typing.NewType("Foo", int)\n'
        'Bar = NamedTuple("Foo", [("Foo", int)])\n'
        'class C(Enum("Foo", "A B")): pass\n'
        'Foo = type("Foo", (), {})\n'
        'Foo = page.type("Foo")\n'
        'Foo = TypeVar("Foo", bound="Foo")\n',
        "Foo",
    )
    rows = [(o.line, o.role, o.spec) for o in ff.occs if o.role != "decl"]
    assert rows == [
        (1, "type_name", "Foo"),
        (1, "string", ""),  # a field's name
        (2, "type_name", "Foo"),
        (3, "type_name", "Bar"),  # the name the call's value is assigned to
        (3, "string_exact", ""),
        (4, "type_name", ""),  # assigned to no name
        (5, "type_name", "Foo"),
        (6, "string_exact", ""),  # only the builtin `type` makes a type by that name
        (7, "type_name", "Foo"),
        (7, "string_annotation", "Foo"),  # the bound is a type
    ]


def test_a_dotted_string_holds_the_path_before_the_segment_the_name_is() -> None:
    ff = _facts('patch("pkg.models.Foo.save")\nx = "Foo.save"\ny = "pkg.Foo.Foo"\n', "Foo")
    assert [(o.line, o.col, o.role, o.spec) for o in ff.occs] == [
        (1, 18, "string_dotted", "pkg.models"),  # a patch of the class's method
        (2, 5, "string", ""),  # no path before the name
        (3, 9, "string_dotted", "pkg"),
        (3, 13, "string_dotted", "pkg.Foo"),
    ]


def test_a_future_feature_is_no_read_of_a_name() -> None:
    ff = _facts("from __future__ import annotations\nfrom m import *\nannotations\n", "annotations")
    assert [(o.line, o.role, o.var) for o in ff.occs] == [(1, "import_spec", -1), (3, "ref", -1)]


def test_a_string_in_literal_or_in_annotated_metadata_is_a_value() -> None:
    ff = _facts(
        'class Dog:\n    pet_type: Literal["Foo"]\n    kind: typing.Literal["Foo"]\n'
        '    owner: Annotated["Foo", Field(description="Foo")]\n'
        '    best: Optional[Literal["Foo"]]\n',
        "Foo",
    )
    assert [(o.line, o.role) for o in ff.occs] == [
        (2, "string_exact"),
        (3, "string_exact"),
        (4, "string_annotation"),  # Annotated's first argument is the type
        (4, "string_exact"),
        (5, "string_exact"),
    ]


def test_a_non_ascii_neighbour_drops_a_match_only_when_it_continues_the_name() -> None:
    ff = _facts("Fooé = 1\nFoo = 2  # Foo’s value, “Foo”\n", "Foo")
    assert [(o.line, o.col, o.role) for o in ff.occs] == [
        (2, 0, "decl"),
        (2, 11, "comment"),
        (2, 29, "comment"),
    ]


def test_members_record_their_receiver_and_its_root_binding() -> None:
    ff = _facts(
        "import pkg.models as pm\nx = Owner()\n"
        "def f(y: Optional[Owner], z: Owner | None, w: None | Owner):\n"
        "    pm.Foo(); x.Foo; y.Foo; self.Foo; C().Foo; z.Foo; w.Foo; (x or y).Foo\n",
        "Foo",
    )
    roots = {v.name: v for v in ff.variables}
    assert {n: roots[n].value_type for n in "xyzw"} == dict.fromkeys("xyzw", "Owner")
    rows = [
        (o.receiver, o.receiver_var, o.call, o.call_name) for o in ff.occs if o.role == "member"
    ]
    assert rows == [
        ("pm", roots["pm"].id, True, ""),
        ("x", roots["x"].id, False, ""),
        ("y", roots["y"].id, False, ""),
        ("self", ROOT_FREE, False, ""),  # `f` is no method
        ("C()", ROOT_FREE, False, "C"),  # `C` is bound nowhere; the receiver calls it
        ("z", roots["z"].id, False, ""),
        ("w", roots["w"].id, False, ""),
        ("(x or y)", -1, False, ""),  # no name to look up
    ]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("x = Owner()\nx = Owner()\n", "Owner"),
        ("x = Owner()\nx = Other()\n", ""),
        ("x = Owner()\nfor x in others: pass\n", ""),
        ("x = []\nx = Owner()\n", ""),
    ],
)
def test_a_receiver_root_is_typed_only_when_every_binding_agrees(
    source: str, expected: str
) -> None:
    ff = _facts(f"{source}x.Foo\n", "Foo")
    (x,) = ff.variables
    assert x.value_type == expected


def test_a_receiver_root_past_the_cap_is_marked_unread() -> None:
    roots = "".join(f"r{i}.Foo\n" for i in range(MAX_RECEIVER_ROOTS))
    ff = _facts(f"import pkg.models as pm\n{roots}pm.Foo\n", "Foo")
    assert ff.occs[-1].receiver == "pm"
    assert ff.occs[-1].receiver_var == ROOT_UNREAD
    assert {o.receiver_var for o in ff.occs[:-1]} == {ROOT_FREE}


def test_the_root_of_a_receivers_type_is_looked_up_for_its_bindings() -> None:
    ff = _facts(
        "from lib import Other\nclass Mine: pass\nx = Mine()\ny = Other()\nz = mod.C()\n"
        "w = []\nx.Foo; y.Foo; z.Foo; w.Foo\n",
        "Foo",
    )
    assert {v.name: (v.kinds, v.value_type) for v in ff.variables} == {
        "Other": (("from_import",), ""),
        "Mine": (("class",), ""),
        "x": (("assign",), "Mine"),
        "y": (("assign",), "Other"),
        "z": (("assign",), "mod.C"),  # `mod` is bound nowhere
        "w": (("assign",), "list"),
    }


def test_a_call_of_no_dotted_name_types_nothing_and_reads_no_root() -> None:
    # `Owner().clone` and `a[0].make` name no class: reading their roots would take the
    # last root the cap leaves, which `Other` needs
    reads = "".join(f"r{i}.Foo\n" for i in range(MAX_RECEIVER_ROOTS - 4))
    ff = _facts(
        f"{reads}y = Owner().clone()\nz = a[0].make()\nx = Other()\ny.Foo; z.Foo; x.Foo\n",
        "Foo",
    )
    typed = {v.name: v.value_type for v in ff.variables if v.name in ("x", "y", "z")}
    assert typed == {"x": "Other", "y": "", "z": ""}


@pytest.mark.parametrize(
    ("roots", "expected"), [(MAX_RECEIVER_ROOTS - 1, "Other"), (MAX_RECEIVER_ROOTS, "")]
)
def test_a_variable_typed_by_a_root_past_the_cap_is_untyped(roots: int, expected: str) -> None:
    reads = "".join(f"r{i}.Foo\n" for i in range(roots - 1))
    ff = _facts(f"{reads}x = Other()\nx.Foo\n", "Foo")
    assert next(v.value_type for v in ff.variables if v.name == "x") == expected


def test_a_receiver_word_resolves_to_the_scope_that_binds_it() -> None:
    ff = _facts(
        "class C:\n    def run(self):\n        def cb(self):\n            return self.Foo\n"
        "        return self.Foo, lambda self: self.Foo, [self.Foo for self in xs]\n",
        "Foo",
    )
    found = [_where(ff, o.receiver_var) for o in ff.occs if o.role == "member"]
    assert found == ["function:cb", "function:run", "function:", "comprehension:"]


@pytest.mark.parametrize(
    ("source", "name", "expected"),
    [
        # an annotation an eager evaluation reads by position, before the class binds Foo
        ("Foo = 1\nclass C:\n    x: Foo\n    Foo = 2\n", "Foo", ("class:C", ("module:",))),
        # a class binding a branch, a loop, a `with`, a `try`, a `del`, a bare annotation
        # or a short-circuit may leave unbound: the read then finds the module's
        *(
            (f"Foo = 1\nclass C:\n{binds}    x = Foo\n", "Foo", ("class:C", ("module:",)))
            for binds in (
                "    if a:\n        Foo = 2\n",
                "    for Foo in xs:\n        pass\n",
                "    with make() as Foo:\n        pass\n",
                "    try:\n        from m import Foo\n    except ImportError:\n        pass\n",
                "    Foo = 2\n    del Foo\n",
                "    Foo: int\n",
                "    a and (Foo := 2)\n",
            )
        ),
        # bound unconditionally: one answer
        ("Foo = 1\nclass C:\n    Foo = 2\n    x = Foo\n", "Foo", ("class:C", ())),
        # past it, nothing but a builtin or a star import answers
        ("class C:\n    if a:\n        Foo = 2\n    x = Foo\n", "Foo", ("class:C", ())),
        ("from m import *\nif a:\n    Foo = 2\nFoo\n", "Foo", ("module:", ("free",))),
        ("if a:\n    id = 2\ndef f():\n    return id\n", "id", ("module:", ("free",))),
        # a binding a function makes by `global` only when it runs
        ("def f():\n    global id\n    id = 2\nid\n", "id", ("module:", ("free",))),
        # the loop's next pass reads a class or module binding below the read, and so
        # does a default it evaluates; a function's body reads every binding anyway
        ("for i in xs:\n    if i:\n        x = Foo\n    Foo = 1\n", "Foo", ("free", ("module:",))),
        (
            "Foo = 1\nclass C:\n    while a:\n        x = Foo\n        Foo = 2\n",
            "Foo",
            ("module:", ("class:C",)),
        ),
        ("for i in xs:\n    def f(a=Foo): pass\n    Foo = 1\n", "Foo", ("free", ("module:",))),
        ("for i in xs:\n    def f():\n        return Foo\n    Foo = 1\n", "Foo", ("module:", ())),
    ],
)
def test_a_read_that_may_find_another_binding_holds_it(
    source: str, name: str, expected: tuple[str, tuple[str, ...]]
) -> None:
    ff = _facts(source, name)
    o = [o for o in ff.occs if o.role == "ref"][-1]
    assert (_where(ff, o.var), tuple(_where(ff, v) for v in o.also)) == expected


@pytest.mark.parametrize(
    ("outside", "expected"),
    [("import pkg as m\n", ("module:",)), ("", ()), ("from x import *\n", ("free",))],
)
def test_a_receiver_root_that_may_find_another_binding_holds_it(
    outside: str, expected: tuple[str, ...]
) -> None:
    ff = _facts(f"{outside}class C:\n    if a:\n        m = 2\n    x = m.Foo\n", "Foo")
    o = next(o for o in ff.occs if o.role == "member")
    assert _where(ff, o.receiver_var) == "class:C"
    assert tuple("free" if v == ROOT_FREE else _where(ff, v) for v in o.also) == expected


def test_methods_record_their_receiver_unless_static() -> None:
    ff = _facts(
        "class C(Base, *mixins, metaclass=M):\n    def a(self): pass\n    @classmethod\n"
        "    def b(cls): pass\n    @staticmethod\n    def c(x): pass\n",
        "self",
        "cls",
        "x",
    )
    methods = {s.owner: s.receiver for s in ff.scopes if s.kind == "function"}
    assert methods == {"a": "self", "b": "cls", "c": ""}
    assert next(s.bases for s in ff.scopes if s.owner == "C") == ("Base", "*mixins")


def test_a_class_whose_name_or_bases_read_the_name_has_its_scope() -> None:
    # a member target's family reads a subclass's other bases, though its body holds none
    ff = _facts(
        "class Sub(Mixin, Owner):\n    pass\nclass Apart(Mixin):\n    pass\n"
        "class Leaf(Mixin, Mid):\n    pass\n",
        "Owner",
        "Leaf",
    )
    assert [(s.owner, s.bases) for s in ff.scopes if s.kind == "class"] == [
        ("Sub", ("Mixin", "Owner")),
        ("Leaf", ("Mixin", "Mid")),
    ]


def test_a_function_a_fixture_decorator_marks_has_its_scope_marked() -> None:
    ff = _facts(
        "@pytest.fixture\ndef a(db): pass\n@fixture(scope='module')\ndef b(db): pass\n"
        "@other\ndef c(db): pass\ndef d(db): pass\nclass e:\n    db = 1\n",
        "db",
    )
    marked = {s.owner: s.fixture for s in ff.scopes if s.owner}
    assert marked == {"a": True, "b": True, "c": False, "d": False, "e": False}


@pytest.mark.parametrize(
    ("source", "dynamic"),
    [
        ("exec(code)\n", True),
        ("def load():\n    exec(code)\n", True),
        ("eval(source)\n", True),  # a walrus binds
        ("globals().update(plugins)\n", True),
        ("del globals()['Foo']\n", True),
        ("install_plugins(globals())\n", True),  # code the dict is handed to may write it
        ("setattr(sys.modules[__name__], name, impl)\n", True),
        ("def init(self, **kw):\n    for k, v in kw.items():\n        setattr(self, k, v)\n", True),
        ("class Registry:\n    for name in HANDLERS:\n        locals()[name] = make(name)\n", True),
        ("def load():\n    vars().update(plugins)\n", True),
        ("obj.__dict__.update(state)\n", True),
        ("mod = sys.modules[__name__]\n", True),
        ("mod = sys.modules.get(__name__)\n", True),
        # the builtins by their module, and a frame's namespaces
        ("builtins.exec(code)\n", True),
        ("__builtins__.setattr(mod, name, impl)\n", True),
        ('sys._getframe().f_globals["Foo"] = int\n', True),
        ("frame.f_locals.update(ns)\n", True),
        # a read counts too: no rule proves where the dict goes
        ("x = globals()['Foo']\n", True),
        ("'Foo' in vars(obj)\n", True),
        ("same = self.__dict__ == other.__dict__\n", True),
        (
            "job.exec(code)\nobj.setattr(k)\n# exec(code)\ns = 'globals().update(x)'\n"
            "# sys.modules[__name__]\nt = 'x.__dict__'\nbuiltins.print(x)\n"
            "# sys.modules.get(__name__)\nu = 'frame.f_globals'\n",
            False,
        ),
    ],
)
def test_a_file_that_may_bind_a_name_by_a_computed_one_is_dynamic(
    source: str, dynamic: bool
) -> None:
    assert _facts(source, "Foo").scopes[0].dynamic is dynamic


def test_star_specs_fixture_names_and_line_text() -> None:
    long = "x" * 200
    ff = _facts(
        "from .models import *\nif TYPE_CHECKING:\n    from typing import *\n"
        f'@pytest.fixture(name="client")\ndef Foo(): pass\nFoo  # {long}\n',
        "Foo",
    )
    assert ff.star_specs == (".models", "typing")
    client = next(s for s in ff.scopes if s.owner == "Foo")
    assert (client.fixture_name, client.fixture_decl) == ("client", -1)  # no searched name
    named = _facts('@pytest.fixture(name="Foo")\ndef Foo(): pass\n', "Foo")
    fx = next(s for s in named.scopes if s.owner == "Foo")
    assert (fx.fixture_name, named.occs[fx.fixture_decl].line) == ("Foo", 1)
    assert ff.line_text[0] == (5, "def Foo(): pass")
    assert ff.line_text[1][1].endswith("…") and len(ff.line_text[1][1].encode()) <= 163
    assert not ff.has_error and ff.status == "ok"


@pytest.mark.parametrize(
    "block",
    [
        "while True:\n    from compat import *\n    break\n",
        "for _ in range(1):\n    from compat import *\n",
        "match x:\n    case 1:\n        from compat import *\n",
        "try:\n    pass\nexcept* OSError:\n    from compat import *\n",
        "if True:\n    from compat import \\\n        *\n",
    ],
)
def test_a_star_import_in_any_module_level_block_is_a_star_spec(block: str) -> None:
    assert _facts(f"class Foo: ...\n{block}", "Foo").star_specs == ("compat",)


def test_a_file_that_could_not_be_read_has_its_status_and_nothing_else() -> None:
    ff = failed_facts("a.py", "blob", "python", ("Foo",), "parse_failed")
    assert (ff.status, ff.occs, ff.variables, ff.weight()) == ("parse_failed", (), (), 512)
