"""Shadowing: the lines where the new name would change what a name means once the edits
apply."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

import pytest

from server.code.domain.declaration import grammar_for, parser_for
from server.code.domain.rename.bind import bind, place
from server.code.domain.rename.conflicts import shadowing
from server.code.domain.rename.facts import FileFacts, file_facts
from server.code.domain.rename.index_facts import Def, Family, IndexFacts
from server.code.domain.rename.limits import MAX_CONFLICTS
from server.code.domain.rename.modules import module_set, resolver

pytest.importorskip("tree_sitter_python")

FOO = Def("m::Foo", "Foo", "class", "m.py", 1, 1, ("t",))
OWNER = Def("m::Owner", "Owner", "class", "m.py", 1, 5, ("own",))
SUB = Def("m::Sub", "Sub", "class", "m.py", 6, 8, ("sub",))
SAVE = Def("m::Owner::save", "save", "function", "m.py", 2, 3, ("t",))


def _conflicts(
    source: str,
    new: str,
    target: Def = FOO,
    owner: str = "",
    *,
    others: Mapping[str, str] | None = None,
    **kw: object,
) -> list[tuple[str, int]]:
    """The conflicts of renaming `target`, defined in `source`, its file, with `others`
    beside it. A member target's facts are searched for its family classes too."""
    family = kw.get("family")
    subclasses = family.subclasses if isinstance(family, Family) else ()
    names = tuple(n for n in (target.name, new, owner, *(d.name for d in subclasses)) if n)
    facts: dict[str, FileFacts] = {}
    for path, text in {target.path: source, **(others or {})}.items():
        data, grammar = text.encode(), grammar_for(path) or ""
        facts[path] = file_facts(path, "b", grammar, data, parser_for(grammar).parse(data), names)
    ix = IndexFacts((target,), (target,), (), {}, {}, {}, frozenset(), frozenset(), None, ())
    ix = replace(ix, **kw)  # type: ignore[arg-type]
    found = place(ix, facts)
    assert found is not None
    resolve = resolver(ix.includes, ix.roots, ix.indexed, facts)
    decls = found.owner_decls if owner else found.decls
    modules = module_set(owner or target.name, decls, facts, resolve, indexed=ix.indexed)
    sites = bind(found, ix, facts, facts.keys(), {}, modules, resolve, new)
    return shadowing(sites, facts, ix, found, new, modules, resolve)


@pytest.mark.parametrize(
    ("source", "new", "lines"),
    [
        ("class Foo: pass\nFoo()\n", "Bar", []),
        ("class Foo: pass\nBar = 2\n", "Bar", [2]),  # declared
        ("class Foo: pass\ndef f():\n    Bar = 1\n    return Foo()\n", "Bar", [4]),  # capture
        ("class Foo: pass\ndef f():\n    def Bar(): pass\n", "Bar", []),  # no read meets it
        ("class Foo: pass\nlen([])\n", "len", [2]),  # reverse capture of a builtin
        ("class Foo: pass\ndef f(len):\n    return len\n", "len", []),  # still the param
        # a class's `len` that may not be bound: then the read would find the target
        ("class Foo: pass\nclass C:\n    if a:\n        len = 1\n    x = len\n", "len", [5]),
        (
            "class Foo: pass\nclass C:\n    Bar = 1\n    def f(self):\n        return Foo()\n",
            "Bar",
            [],
        ),
        # a def's type parameter, which its annotations read first
        ("class Foo: pass\ndef f[Bar](x: Foo) -> Bar: ...\n", "Bar", [2]),
    ],
)
def test_a_module_targets_conflicts(source: str, new: str, lines: list[int]) -> None:
    assert _conflicts(source, new) == [("m.py", n) for n in lines]


@pytest.mark.parametrize(
    ("use", "new", "lines"),
    [
        # the alias already names the target; renaming it keeps the alias
        ("from m import Foo as Bar\nBar()\n", "Bar", []),
        # the file's own binding of the new name competes with the star import for what
        # the file exports
        ("from m import *\nBar = 1\nx = Foo()\n", "Bar", [2]),
        # the star import would supply the new name to a read of a builtin, whether or
        # not the file reads the target
        ("from m import *\nx = Foo()\nlen([])\n", "len", [3]),
        ("from m import *\nlen([])\n", "len", [2]),
        ("from m import *\nx = Foo()\n", "Bar", []),
        # a star import from outside the set leaves the file no edits, but the later star
        # import of the set would then supply Bar in place of other's
        ("from other import *\nfrom m import *\nx = Bar()\ny = Foo()\n", "Bar", [3]),
    ],
)
def test_conflicts_in_a_file_that_imports_the_target(use: str, new: str, lines: list[int]) -> None:
    found = _conflicts(
        "class Foo: pass\n", new, others={"use.py": use}, includes={"use.py": frozenset({"m.py"})}
    )
    assert found == [("use.py", n) for n in lines]


def test_a_barrel_that_binds_the_new_name_beside_a_star_import_of_the_target() -> None:
    # `from pkg import Foo` would become `from pkg import Bar`, which binds other's Bar
    others = {
        "pkg/__init__.py": "from m import *\nfrom other import Bar\n",
        "app/a.py": "from pkg import Foo\n",
    }
    includes = {
        "pkg/__init__.py": frozenset({"m.py", "other.py"}),
        "app/a.py": frozenset({"pkg/__init__.py"}),
    }
    found = _conflicts("class Foo: pass\n", "Bar", others=others, includes=includes)
    assert found == [("pkg/__init__.py", 2)]


CONFTEST_DB = Def("tests.conftest::db", "db", "fixture", "tests/conftest.py", 2, 3, ("t",))
CONFTEST = "@pytest.fixture\ndef db():\n    return 1\n@pytest.fixture\ndef user(db):\n    return db.user()\n"
# a fixture of the new name under a decorator other than `pytest.fixture`: a function
DATABASE = Def("x::database", "database", "function", "", 2, 3, ("d",))


@pytest.mark.parametrize(
    "database",
    [
        # pytest gives the tests below tests/sub/ this `database`, not the renamed target,
        # once `user` requests `database`: a request follows the test's location
        "tests/sub/conftest.py",
        "conftest.py",
        "tests/other/conftest.py",
        "tests/test_b.py",
        "app/plugin.py",
    ],
)
def test_every_fixture_of_the_new_name_is_a_conflict(database: str) -> None:
    others = {
        "tests/conftest.py": CONFTEST,
        "tests/sub/test_x.py": "def test_x(user):\n    assert user\n",
    }
    defs = (Def("x::database", "database", "fixture", database, 2, 3, ("d",)),)
    found = _conflicts("", "database", CONFTEST_DB, others=others, new_name_defs=defs)
    assert found == [(database, 2)]


@pytest.mark.parametrize(
    ("database", "line"),
    [
        # the index names it `make_db`, while pytest serves it as `database`
        ('@pytest.fixture(name="database")\ndef make_db():\n    return 2\n', 1),
        # the index reads `pytest.fixture` alone, and records this one as a function
        ("@pytest_asyncio.fixture\nasync def database():\n    return 2\n", 2),
    ],
)
def test_a_fixture_of_the_new_name_the_index_names_otherwise_is_a_conflict(
    database: str, line: int
) -> None:
    # a file the facts hold: it names `db` too
    others = {
        "tests/conftest.py": CONFTEST,
        "tests/sub/conftest.py": f"{database}def test_db(db):\n    assert db\n",
    }
    defs = (replace(DATABASE, path="tests/sub/conftest.py"),)
    found = _conflicts("", "database", CONFTEST_DB, others=others, new_name_defs=defs)
    assert found == [("tests/sub/conftest.py", line)]


@pytest.mark.parametrize(
    ("path", "held", "conflict"),
    [
        ("tests/sub/conftest.py", "", True),
        ("tests/test_b.py", "", True),
        ("test_b.py", "", True),
        ("app/db.py", "", False),  # no test module
        # the parse of a file the facts hold shows no fixture decorator
        ("tests/sub/conftest.py", "import os\ndef database():\n    pass\ndb = 1\n", False),
    ],
)
def test_a_function_of_the_new_name_in_a_test_module_the_plan_does_not_read_is_a_conflict(
    path: str, held: str, conflict: bool
) -> None:
    # `@pytest_asyncio.fixture async def database()` in a file without `db`, which the
    # index records as a function on line 2
    others = {"tests/conftest.py": CONFTEST, **({path: held} if held else {})}
    defs = (replace(DATABASE, path=path),)
    found = _conflicts("", "database", CONFTEST_DB, others=others, new_name_defs=defs)
    assert found == ([(path, 2)] if conflict else [])


def test_conflicts_are_capped() -> None:
    source = "class Foo: pass\n" + "".join(
        f"def f{i}():\n    Bar = 1\n    Foo()\n" for i in range(30)
    )
    assert len(_conflicts(source, "Bar")) == MAX_CONFLICTS


MEMBERS = (
    "class Owner:\n"
    "    def save(self):\n"
    "        return 1\n"
    "    store = None\n"
    "\n"
    "class Sub(Owner):\n"
    "    def go(self):\n"
    "        return self.store\n"
    "    def store(self): pass\n"
    "class Apart:\n"
    "    def go(self):\n"
    "        return self.store\n"
)


@pytest.mark.parametrize("generic", ["", "[T]"])  # a method's type parameters lie between
def test_a_member_targets_conflicts_in_its_class_family(generic: str) -> None:
    family = Family(OWNER, (SUB,), (), (), (), (), True)
    defs = (
        Def("m::Sub::store", "store", "function", "m.py", 9, 9, ("s",)),
        Def("x::Apart::store", "store", "function", "x.py", 3, 3, ("x",)),
    )
    source = MEMBERS.replace("def go(", f"def go{generic}(")
    found = _conflicts(source, "store", SAVE, "Owner", family=family, new_name_defs=defs)
    # the owner's own binding, `self.store` in a subclass, and a subclass's definition
    assert found == [("m.py", 4), ("m.py", 8), ("m.py", 9)]


@pytest.mark.parametrize(
    ("binding", "line"),
    [("    if X:\n        store = None\n", 6), ("    from x import store\n", 5)],
)
def test_a_subclass_body_binding_of_the_new_name_the_index_records_no_member_for_is_a_conflict(
    binding: str, line: int
) -> None:
    # a Sub's `store` would be its own binding, not the renamed method
    source = (
        "class Owner:\n"
        "    def save(self):\n"
        "        return 1\n"
        "class Sub(Owner):\n"
        f"{binding}"
        "class Apart:\n"
        "    store = None\n"
    )
    sub = replace(SUB, start_line=4)
    family = Family(OWNER, (sub,), (), (), (), (), True)
    found = _conflicts(source, "store", SAVE, "Owner", family=family)
    assert found == [("m.py", line)]  # and not Apart's


def test_a_member_of_the_new_name_on_a_subclasss_other_base_is_a_conflict() -> None:
    # Sub's `store` would be Mixin's, which comes first in its method order
    source = (
        "class Owner:\n"
        "    def save(self):\n"
        "        return 1\n"
        "class Mixin:\n"
        "    def store(self): pass\n"
        "class Sub(Mixin, Owner):\n"
        "    pass\n"
        "class Apart:\n"
        "    def go(self):\n"
        "        self.store = 1\n"
    )
    sub = replace(SUB, start_line=6)
    defs = (Def("m::Mixin::store", "store", "function", "m.py", 5, 5, ("x",)),)
    family = Family(OWNER, (sub,), (), (), (), (), True)
    found = _conflicts(source, "store", SAVE, "Owner", family=family, new_name_defs=defs)
    assert found == [("m.py", 5)]


LEAF_SOURCE = (
    "class Owner:\n"
    "    def save(self):\n"
    "        return 1\n"
    "class Mid(Owner):\n"
    "    pass\n"
    "class Mixin:\n"
    "    def store(self): pass\n"
    "class Leaf(Mixin, Mid):\n"
    "    pass\n"
)


MID = replace(SUB, qualified_name="m::Mid", name="Mid", start_line=4)


@pytest.mark.parametrize(
    ("subclasses", "complete"),
    [
        ((MID, replace(SUB, qualified_name="m::Leaf", name="Leaf", start_line=8)), True),
        # `class SqlRepo(Mixin, Owner): pass` in a file no plan parses: its bases may be
        # any class
        (
            (
                replace(
                    SUB, qualified_name="sql::SqlRepo", name="SqlRepo", path="sql.py", start_line=1
                ),
            ),
            True,
        ),
        # a family read that stopped before Leaf: a subclass past it may have any base
        ((MID,), False),
    ],
)
def test_a_member_of_the_new_name_on_a_mixin_beyond_the_parse_is_a_conflict(
    subclasses: tuple[Def, ...], complete: bool
) -> None:
    defs = (Def("m::Mixin::store", "store", "function", "m.py", 7, 7, ("x",)),)
    family = Family(OWNER, subclasses, (), (), (), (), complete)
    found = _conflicts(LEAF_SOURCE, "store", SAVE, "Owner", family=family, new_name_defs=defs)
    assert found == [("m.py", 7)]


def test_a_member_of_the_new_name_on_a_base_named_like_a_family_class_is_a_conflict() -> None:
    # User's `store` would be ext.orm's `Model.store`, which comes first in its method order
    source = "class Owner:\n    def save(self):\n        return 1\nclass Model(Owner):\n    pass\n"
    user = (
        "from ext.orm import models\nfrom m import Owner\n"
        "class User(models.Model, Owner):\n    pass\n"
    )
    subclasses = (
        replace(SUB, qualified_name="m::Model", name="Model", start_line=4),
        replace(SUB, qualified_name="user::User", name="User", path="user.py", start_line=3),
    )
    defs = (
        Def("ext.orm.models::Model::store", "store", "function", "ext/orm/models.py", 2, 2, ("x",)),
    )
    found = _conflicts(
        source,
        "store",
        SAVE,
        "Owner",
        others={"user.py": user},
        family=Family(OWNER, subclasses, (), (), (), (), True),
        new_name_defs=defs,
        includes={"user.py": frozenset({"m.py"})},
    )
    assert found == [("ext/orm/models.py", 2)]


TS_FOO = Def("src.m::Foo", "Foo", "class", "src/m.ts", 1, 1, ("t",))
TS_PATHS = frozenset(
    {
        "src/m.ts",
        "src/index.ts",
        "src/other.ts",
        "src/use.ts",
        "src/reexp.ts",
        "src/services/index.ts",
        "src/services/account.ts",
        "src/services/gone.ts",
    }
)
NESTED = 'export * from "./m";\nexport * from "./services";\n'


@pytest.mark.parametrize(
    ("models", "others", "expected"),
    [
        # the file exports another binding under the new name
        ('export class Foo {}\nexport { Baz as Bar } from "./other";\n', {}, [("src/m.ts", 2)]),
        ('export class Foo {}\nexport { Bar } from "./other";\n', {}, [("src/m.ts", 2)]),
        # ... or will beat the one its `export *` hands out, as a re-exporting barrel will
        ('export class Foo {}\nexport * from "./other";\n', {}, [("src/m.ts", 0)]),
        (
            "export class Foo {}\n",
            {"src/index.ts": 'export { Foo } from "./m";\nexport * from "./other";\n'},
            [("src/index.ts", 0)],
        ),
        # a barrel that re-exports the target exports the new name itself
        (
            "export class Foo {}\n",
            {"src/index.ts": 'export * from "./m";\nexport { Bar } from "./other";\n'},
            [("src/index.ts", 2)],
        ),
        # ... or star-exports a module the index says defines it
        (
            "export class Foo {}\n",
            {"src/index.ts": 'export * from "./m";\nexport * from "./other";\n'},
            [("src/index.ts", 0)],
        ),
        # ... or star-exports a package, which may export it whatever the index holds, as
        # may a package a file of the set star-exports
        (
            "export class Foo {}\n",
            {"src/index.ts": 'export * from "./m";\nexport * from "@mui/material";\n'},
            [("src/index.ts", 0)],
        ),
        ('export class Foo {}\nexport * from "pkg";\n', {}, [("src/m.ts", 0)]),
        # ... or one through a barrel the facts read, or one they did not read while the
        # index defines the new name
        (
            "export class Foo {}\n",
            {
                "src/index.ts": NESTED,
                "src/services/index.ts": 'export * from "./account";\n',
                "src/services/account.ts": "export class Bar {}\n",
            },
            [("src/index.ts", 0)],
        ),
        (
            "export class Foo {}\n",
            {
                "src/index.ts": NESTED,
                "src/services/index.ts": 'export * from "./account";\nexport * from "./gone";\n',
                "src/services/account.ts": "export class Account {}\n",
            },
            [("src/index.ts", 0)],
        ),
        (
            "export class Foo {}\n",
            {
                "src/index.ts": NESTED,
                "src/services/index.ts": 'export * from "./account";\n',
                "src/services/account.ts": "export class Account {}\n",
            },
            [],
        ),
        # a file that only re-exports the target declares the new name
        (
            "export class Foo {}\n",
            {"src/reexp.ts": 'export { Foo } from "./m";\nexport class Bar {}\n'},
            [("src/reexp.ts", 2)],
        ),
        # a member or a type of the new name elsewhere shadows nothing
        (
            "export class Foo {}\nconst o = { Bar: 1, x: Foo };\n",
            {"src/use.ts": 'import { Foo } from "./m";\nfunction f() { return Foo; }\n'},
            [],
        ),
    ],
)
def test_a_javascript_module_that_exports_the_new_name_is_a_conflict(
    models: str, others: dict[str, str], expected: list[tuple[str, int]]
) -> None:
    other = Def("src.other::Bar", "Bar", "class", "src/other.ts", 1, 1, ("o",))
    got = _conflicts(
        models,
        "Bar",
        TS_FOO,
        others={"src/other.ts": "export class Bar {}\n", **others},
        new_name_defs=(other,),
        indexed=TS_PATHS,
    )
    assert got == expected


@pytest.mark.parametrize(
    ("bar", "expected"),
    [
        # two includes may be what the barrel's other `export *` names, which the facts
        # then do not read, while the index defines the new name in a module
        (
            Def("src.other::Bar", "Bar", "class", "src/other.ts", 1, 1, ("o",)),
            [("src/index.ts", 0)],
        ),
        # a definition in another language's file is no module's export
        (Def("pkg.other::Bar", "Bar", "class", "pkg/other.py", 1, 1, ("o",)), []),
    ],
)
def test_a_barrels_export_star_that_no_include_is_sure_to_be(
    bar: Def, expected: list[tuple[str, int]]
) -> None:
    services = frozenset({"src/a/services.ts", "src/b/services.ts"})
    got = _conflicts(
        "export class Foo {}\n",
        "Bar",
        TS_FOO,
        others={"src/index.ts": 'export * from "./m";\nexport * from "@app/services";\n'},
        new_name_defs=(bar,),
        includes={"src/index.ts": services | {"src/m.ts"}},
        indexed=TS_PATHS | services,
    )
    assert got == expected
