"""Pass A over TypeScript and JavaScript: each occurrence of a searched name gets its role,
the scope its lookup starts in and the variable it resolves to, by the language's own
scoping rules; and Pass B over those facts, for the rules only these languages have."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from server.code.domain.declaration import grammar_for, parser_for
from server.code.domain.rename.bind import Sites, bind, place
from server.code.domain.rename.facts import ROOT_FREE, FileFacts, file_facts, method_of
from server.code.domain.rename.index_facts import Def, Family, IndexFacts
from server.code.domain.rename.modules import module_set, resolver

pytest.importorskip("tree_sitter_typescript")
pytest.importorskip("tree_sitter_javascript")


def _facts(source: str, *names: str, path: str = "src/m.ts") -> FileFacts:
    data, grammar = source.encode(), grammar_for(path) or ""
    return file_facts(path, "blob", grammar, data, parser_for(grammar).parse(data), names)


def _where(ff: FileFacts, var: int) -> str:
    """The scope a variable binds in, as `kind:owner`; `free` for no variable."""
    if var < 0:
        return "free"
    scope = ff.scopes[ff.variables[var].scope]
    return f"{scope.kind}:{scope.owner}"


def _occs(source: str, name: str = "Foo", path: str = "src/m.ts") -> list[tuple[int, str, str]]:
    """(line, role, where its variable binds) of every occurrence of `name`."""
    ff = _facts(source, name, "Bar", path=path)
    return [(o.line, o.role, _where(ff, o.var)) for o in ff.occs if o.name == name]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # `var` binds in its function, past the blocks around it; `let` and `const` in
        # the nearest block, and a read outside it finds the outer binding
        (
            "function f() {\n  if (a) { var Foo = 1; }\n  return Foo;\n}\n",
            [(2, "decl", "function:f"), (3, "ref", "function:f")],
        ),
        (
            "let Foo = 1;\nfunction f() {\n  if (a) { const Foo = 2; Foo; }\n  return Foo;\n}\n",
            [
                (1, "decl", "module:"),
                (3, "decl", "block:"),
                (3, "ref", "block:"),
                (4, "ref", "module:"),
            ],
        ),
        (
            "for (var Foo of xs) {}\nfor (let Foo = 0; ; ) { Foo; }\nFoo;\n",
            [
                (1, "decl", "module:"),
                (2, "decl", "block:"),
                (2, "ref", "block:"),
                (3, "ref", "module:"),
            ],
        ),
        # a function declaration binds in its block, and a read before it finds it
        (
            "Foo();\n{ Foo(); function Foo() {} }\nfunction Foo() {}\n",
            [
                (1, "ref", "module:"),
                (2, "ref", "block:"),
                (2, "decl", "block:"),
                (3, "decl", "module:"),
            ],
        ),
        # a function or class expression's name binds inside it alone, and the class's
        # methods see it
        (
            "const f = function Foo() { return Foo; };\nFoo;\n",
            [(1, "decl", "function:Foo"), (1, "ref", "function:Foo"), (2, "ref", "free")],
        ),
        (
            "const C = class Foo { static m() { return Foo; } };\nFoo;\n",
            [(1, "decl", "class:C"), (1, "ref", "class:C"), (2, "ref", "free")],
        ),
        # parameters, defaults and `catch` bind in their function or clause
        (
            "function f(Foo, { a = Foo }, ...rest) { return Foo; }\n"
            "const g = Foo => Foo;\ntry {} catch (Foo) { Foo; }\n",
            [
                (1, "decl", "function:f"),
                (1, "ref", "function:f"),
                (1, "ref", "function:f"),
                (2, "decl", "function:"),
                (2, "ref", "function:"),
                (3, "decl", "block:"),
                (3, "ref", "block:"),
            ],
        ),
        # destructuring: a pattern's value binds, its key reads a member, and a shorthand
        # does both; an assignment's pattern writes the variables it names
        (
            "const { Foo, a: { b: Foo2 }, c: Foo3 = Foo } = obj;\nlet [x, ...Foo4] = y;\n"
            "({ Foo } = obj);\n",
            [(1, "member", "module:"), (1, "ref", "module:"), (3, "pattern", "module:")],
        ),
    ],
)
def test_bindings_and_reads_resolve_by_javascript_scopes(
    source: str, expected: list[tuple[int, str, str]]
) -> None:
    assert _occs(source) == expected


def test_imports_bind_the_module_scope_and_name_their_module() -> None:
    source = (
        'import Foo from "./a";\nimport { Foo as F, Bar } from "./b";\n'
        'import * as Foo2 from "./c";\nimport { Foo as Foo3 } from "./d";\n'
    )
    ff = _facts(source, "Foo", "F", "Bar", "Foo2")
    occs = {(o.line, o.name): o for o in ff.occs}
    assert occs[(1, "Foo")].role == "decl"
    assert ff.variables[occs[(1, "Foo")].var].imports[0][:3] == ("default_import", "./a", "default")
    # an aliased specifier names the module's export, and the alias binds
    assert (occs[(2, "Foo")].role, occs[(2, "Foo")].spec) == ("import_spec", "./b")
    assert ff.variables[occs[(2, "F")].var].imports[0][:3] == ("import_alias", "./b", "Foo")
    assert ff.variables[occs[(2, "Bar")].var].imports[0][:3] == ("import", "./b", "Bar")
    assert ff.variables[occs[(3, "Foo2")].var].imports[0][:3] == ("namespace_import", "./c", "")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("const Foo = 1;\nexport { Foo };\n", [("decl", ""), ("export_spec", "")]),
        ("const Foo = 1;\nexport { Foo as Bar };\n", [("decl", ""), ("export_spec", "Bar")]),
        ('export { Foo } from "./m";\n', [("reexport_spec", "./m")]),
        ('export { Foo as Baz } from "./m";\n', [("import_spec", "./m")]),
        ('export { Baz as Foo } from "./m";\n', [("key", "export")]),
        ('export * as Foo from "./m";\n', [("key", "export")]),
    ],
)
def test_exports_name_the_local_binding_the_module_or_the_public_name(
    source: str, expected: list[tuple[str, str]]
) -> None:
    ff = _facts(source, "Foo")
    assert [(o.role, o.spec) for o in ff.occs] == expected
    exported = [o for o in ff.occs if o.role == "export_spec"]
    assert all(o.var == ff.occs[0].var for o in exported)  # the local binding


def test_a_star_export_is_a_star_spec_and_a_named_one_is_not() -> None:
    source = 'export * from "./a";\nexport * as N from "./b";\nexport { X } from "./c";\n'
    assert _facts(source, "Foo").star_specs == ("./a",)


def test_member_key_and_shorthand() -> None:
    source = (
        "o.Foo();\nconst x = { Foo: 1, Foo };\nconst y = { Foo() {} };\n"
        "class C { Foo = 1; }\n<Foo.Bar Foo={1}>Foo</Foo.Bar>;\n"
    )
    assert _occs(source, path="src/m.tsx") == [
        (1, "member", "free"),
        (2, "key", "free"),
        (2, "shorthand", "free"),
        (3, "decl", "object:y"),
        (4, "decl", "class:C"),
        (5, "ref", "free"),
        (5, "key", "free"),
        (5, "jsx_text", "free"),
        (5, "ref", "free"),
    ]


@pytest.mark.parametrize("path", ["src/Head.tsx", "src/Head.jsx"])
def test_a_lowercase_jsx_tag_names_an_element_and_reads_no_variable(path: str) -> None:
    """`<title>` is `createElement("title")`, and `<svg:title>` and `xlink:title` pass
    strings too, as a hyphenated tag (`<my-title>`) does: those tags are mentions, and
    only the call reads the import. A tag that starts with a capital reads its variable,
    flagged as a tag, unless a hyphen makes it one token (`<Foo-bar />`)."""
    title = Def("src.strings::title", "title", "function", "src/strings.ts", 1, 1, ("t",))
    files = {
        "src/strings.ts": "export function title(s: string) {}\n",
        path: (
            'import { title } from "./strings";\n'
            'export const Head = () => <title>{title("Home")}</title>;\n'
            'export const Icon = () => <svg:title xlink:title="x" />;\n'
            'export const Card = () => <my-title>{title("x")}</my-title>;\n'
        ),
    }
    sites = _sites(files, title, "pageTitle")
    assert sites.edits == {
        "src/strings.ts": [(1, 16, 21, "pageTitle")],
        path: [(1, 9, 14, "pageTitle"), (2, 34, 39, "pageTitle"), (4, 37, 42, "pageTitle")],
    }
    assert sites.unresolved == []
    assert sorted(sites.mentions) == [(path, 2), (path, 3), (path, 4)]
    tags = [(o.col, o.role) for o in _facts(files[path], "title", path=path).occs if o.line == 4]
    assert tags == [(30, "text"), (37, "ref"), (53, "text")]
    ff = _facts("<Foo />;\n<Foo>{Foo}</Foo>;\n<Foo-bar />;\n", "Foo", path=path)
    assert [(o.line, o.role, o.var, o.tag) for o in ff.occs] == [
        (1, "ref", -1, True),
        (2, "ref", -1, True),
        (2, "ref", -1, False),
        (2, "ref", -1, True),
        (3, "text", -1, False),
    ]


def test_a_type_and_a_value_of_one_name_are_two_variables() -> None:
    source = (
        "interface Foo {}\nconst Foo = 1;\nlet x: Foo = Foo;\nclass Bar {}\nlet y: Bar = Bar;\n"
    )
    ff = _facts(source, "Foo", "Bar")
    foo = [v for v in ff.variables if v.name == "Foo"]
    assert [(v.kinds, v.type_only, v.value_only) for v in foo] == [
        (("interface",), True, False),
        (("const",), False, True),
    ]
    reads = {(o.line, o.col): o for o in ff.occs if o.line in (3, 5)}
    assert (reads[(3, 7)].role, reads[(3, 7)].var) == ("type_ref", foo[0].id)
    assert (reads[(3, 13)].role, reads[(3, 13)].var) == ("ref", foo[1].id)
    # a class is both
    assert reads[(5, 7)].var == reads[(5, 13)].var >= 0


def test_with_or_a_direct_eval_makes_the_file_dynamic() -> None:
    assert _facts("with (o) { Foo; }\n", "Foo", path="src/m.js").scopes[0].dynamic
    assert _facts("function f() { eval('Foo'); }\n", "Foo").scopes[0].dynamic
    assert not _facts("o.eval('Foo');\nconst w = 'with (x)';\n", "Foo").scopes[0].dynamic


def test_this_passes_through_arrow_functions_to_the_method() -> None:
    source = (
        "class C {\n  save() {\n    this.save();\n    xs.map(() => this.save());\n"
        "    xs.map(function () { this.save(); });\n  }\n  run = () => this.save();\n}\n"
    )
    ff = _facts(source, "save")
    found = {o.line: method_of(ff, o) for o in ff.occs if o.role == "member"}
    assert {line: m.owner if m else None for line, m in found.items()} == {
        3: "save",
        4: "save",
        5: None,  # a function's own `this`
        7: "",  # a field's initializer, whose `this` is the instance too
    }
    assert all(o.receiver_var == ROOT_FREE for o in ff.occs if o.role == "member")


def test_enum_and_interface_members_bind_in_their_body() -> None:
    source = "enum Color { Foo, Bar = 2 }\ninterface I { Foo: number; Bar(): void }\nColor.Foo;\n"
    assert _occs(source) == [
        (1, "decl", "class:Color"),
        (2, "decl", "class:I"),
        (3, "member", "free"),
    ]
    ff = _facts(source, "Foo")
    assert ff.occs[-1].receiver == "Color"


def test_an_enum_body_reads_its_own_members() -> None:
    """Inside its body an enum's members are read by their names, before any outer
    binding of the name; outside it only through the enum."""
    source = "const A = 1;\nenum E { A = 2, B = A }\nA;\n"
    assert _occs(source, "A") == [
        (1, "decl", "module:"),
        (2, "decl", "class:E"),
        (2, "ref", "class:E"),
        (3, "ref", "module:"),
    ]


def test_a_parameter_property_binds_the_parameter() -> None:
    source = "class C {\n  constructor(private Foo: number) { Foo; this.Foo; }\n}\n"
    assert _occs(source) == [
        (2, "decl", "function:constructor"),
        (2, "ref", "function:constructor"),
        (2, "member", "free"),
    ]


def test_a_generic_class_reads_its_type_parameters_in_its_methods_and_bases() -> None:
    source = "class C<Foo> extends B<Foo> {\n  m(x: Foo): Foo { return x; }\n}\nlet y: Foo;\n"
    assert _occs(source) == [
        (1, "decl", "annotation:"),
        (1, "type_ref", "annotation:"),
        (2, "type_ref", "annotation:"),
        (2, "type_ref", "annotation:"),
        (4, "type_ref", "free"),
    ]


_THEN = (
    'import("./m").then((m) => m.Foo);\n',
    'import("./m").then(m => m.Foo);\n',
    'import("./m").then(function (m) { return m.Foo; });\n',
    'import("./m").then(({ Foo }) => Foo);\n',
    'import("./m").then(/* lazy */ (m) => m.Foo);\n',
)


@pytest.mark.parametrize(
    ("source", "path"),
    [
        *(
            (source, "src/m.ts")
            for source in (
                'const { Foo } = require("./m");\n',
                'const Foo = require("./m").Foo;\n',
                'const m = require("./m");\nm.Foo;\n',
                "exports.Foo = 1;\n",
                "module.exports = { Foo };\n",
                "module.exports = { Foo: 1 };\n",
                'import Foo = require("./m");\n',
                'const { Foo } = await import("./m");\n',
                *_THEN,
            )
        ),
        *((source, "src/m.js") for source in _THEN),
    ],
)
def test_commonjs_sites(source: str, path: str) -> None:
    """A name CommonJS exports or loads, or a member of what `require` or `import()`
    loads, read through the variable it is bound to: a declarator's, or a parameter of
    the callback `.then` passes the module to."""
    ff = _facts(source, "Foo", path=path)
    assert any(o.name == "Foo" for o in ff.occs)
    for o in ff.occs:
        if o.name == "Foo" and o.role != "commonjs":
            assert o.role in ("member", "ref")
            var = o.receiver_var if o.role == "member" else o.var
            assert ff.occs[ff.variables[var].decls[0]].role == "commonjs"


def test_a_declarations_pattern_reads_the_members_of_the_value_it_destructures() -> None:
    source = (
        "const { Foo, Bar: b } = m;\nconst { a: { Foo: c } } = m;\nfunction f({ Foo }) {}\n"
        "({ Foo } = m);\n"
    )
    ff = _facts(source, "Foo", "Bar")
    assert [(o.line, o.name, o.role, o.receiver) for o in ff.occs] == [
        (1, "Foo", "member", "m"),
        (1, "Bar", "member", "m"),
        (2, "Foo", "member", ""),  # a member of `m.a`
        (3, "Foo", "member", ""),
        (4, "Foo", "pattern", ""),  # writes the variable Foo
    ]


def test_strings_name_their_lookup() -> None:
    source = (
        'o["Foo"];\nif ("Foo" in o) {}\nReflect.get(o, "Foo");\nlog(`Foo ${Foo}`);\n'
        "// Foo\n/Foo/;\nlog('a Foo');\n"
    )
    ff = _facts(source, "Foo")
    assert [(o.line, o.role, o.call_name) for o in ff.occs] == [
        (1, "string_exact", "[]"),
        (2, "string_exact", "in"),
        (3, "string_exact", "Reflect.get"),
        (4, "string", "log"),
        (4, "ref", ""),
        (5, "comment", ""),
        (6, "text", ""),
        (7, "string", "log"),
    ]


def test_a_file_writes_the_specifier_of_every_import_whatever_it_imports() -> None:
    source = (
        'import a from "./a";\nimport "./side.css";\nexport * from "@app/b";\n'
        "const c = require('c');\nconst d = await import(\"./d\");\nimport type { E } from 'e';\n"
    )
    assert _facts(source, "Foo").specs == ("./a", "./side.css", "@app/b", "c", "./d", "e")


# ---------------------------------------------------------------------------- Pass B


def _sites(
    files: Mapping[str, str],
    target: Def,
    new: str = "Bar",
    includes: Mapping[str, frozenset[str]] | None = None,
) -> Sites:
    """The sites of renaming `target`, with the include edges the ingest resolved
    (`includes`)."""
    facts = {path: _facts(text, target.name, new, path=path) for path, text in files.items()}
    ix = IndexFacts(
        (target,), (target,), (), {}, includes or {}, {}, frozenset(files), frozenset(), None, ()
    )
    found = place(ix, facts)
    assert found is not None
    resolve = resolver(ix.includes, ix.roots, ix.indexed, facts)
    modules = module_set(target.name, found.decls, facts, resolve, indexed=ix.indexed)
    return bind(found, ix, facts, facts.keys(), {}, modules, resolve, new)


def _plan(
    files: Mapping[str, str],
    target: Def,
    new: str = "Bar",
    includes: Mapping[str, frozenset[str]] | None = None,
) -> dict[tuple[str, int], str]:
    """(path, line) -> each site's label ('edit', a cause, 'mention') of `_sites`."""
    sites = _sites(files, target, new, includes)
    out = {(p, e[0]): "edit" for p, edits in sites.edits.items() for e in edits}
    out |= {(u.path, u.line): u.cause for u in sites.unresolved}
    out |= {k: "mention" for k in sites.mentions}
    return out


FOO = Def("src.models::Foo", "Foo", "class", "src/models.ts", 1, 1, ("t",))


def test_a_module_target_renames_imports_namespace_members_barrels_and_shorthands() -> None:
    files = {
        "src/models.ts": "export class Foo {}\nexport class FooBar extends Foo {}\n",
        "src/index.ts": 'export * from "./models";\nexport { Foo as Default } from "./models";\n',
        "src/use.ts": (
            'import { Foo } from "./index";\nimport * as m from "./models";\n'
            "new m.Foo();\nconst o = { Foo };\n// Foo\n"
        ),
        "src/other.ts": "const Foo = 1;\nFoo;\n",
    }
    assert _plan(files, FOO) == {
        ("src/models.ts", 1): "edit",
        ("src/models.ts", 2): "edit",
        ("src/index.ts", 2): "edit",
        ("src/use.ts", 1): "edit",
        ("src/use.ts", 3): "edit",
        ("src/use.ts", 4): "edit",
        ("src/use.ts", 5): "mention",
    }


@pytest.mark.parametrize(
    ("spec", "other", "includes", "label"),
    [
        # a `tsconfig` path alias or `baseUrl` only the ingest resolved
        ("@app/models", "react", {"src/models.ts"}, "edit"),
        ("models", "react", {"src/models.ts"}, "edit"),
        ("@app/models", "react", {"src/models.ts", "src/legacy/models.ts"}, "unbound_import"),
        # a package named like the include another import names
        ("@tanstack/models", "./models", {"src/models.ts"}, "unbound_import"),
        # ... or like a file a barrel the file imports forwards, which no include read holds
        ("models", "./lib", {"src/lib/index.ts"}, ""),
        # an exact alias whose name does not end like its file, which no specifier names
        ("@env", "react", {"src/environments/environment.ts"}, "unbound_import"),
        # a package beside an include another specifier's end names
        ("@acme/ui", "@app/models", {"src/models.ts"}, ""),
    ],
)
def test_an_import_the_ingest_resolved_through_a_path_alias(
    spec: str, other: str, includes: set[str], label: str
) -> None:
    files = {
        "src/models.ts": "export class Foo {}\n",
        "src/use.ts": f'import {{ Foo }} from "{spec}";\nimport "{other}";\nnew Foo();\n',
    }
    got = _plan(files, FOO, includes={"src/use.ts": frozenset(includes)})
    sites = {("src/use.ts", 1): label, ("src/use.ts", 3): label} if label else {}
    assert got == {("src/models.ts", 1): "edit", **sites}


def test_a_module_read_through_a_pattern_or_another_modules_export() -> None:
    """`{ Foo } = m` reads `m.Foo` and keeps its variable; `ns.Foo` through an import of
    a repository module's export may read `export * as ns`, which the set does not
    follow, and what a call returns may be a module too."""
    files = {
        "src/models.ts": "export class Foo {}\n",
        "src/index.ts": 'export * as ns from "./models";\n',
        "src/use.ts": (
            'import * as m from "./models";\nimport { ns, make } from "./index";\n'
            "const { Foo } = m;\nnew Foo();\nnew ns.Foo();\nmake().Foo;\n"
            'import * as idx from "./index";\nnew idx.ns.Foo();\n'
        ),
    }
    assert _plan(files, FOO) == {
        ("src/models.ts", 1): "edit",
        ("src/use.ts", 3): "edit",
        ("src/use.ts", 5): "unbound_import",
        ("src/use.ts", 6): "unbound_import",
        ("src/use.ts", 8): "unbound_import",
    }


def test_a_barrel_with_its_own_export_of_the_name_hands_out_no_target() -> None:
    """`export { Foo } from "./c"` beats the barrel's `export * from "./models"`: an
    import through the barrel reads c's Foo, before the rename and after it."""
    files = {
        "src/models.ts": "export class Foo {}\n",
        "src/c.ts": "export class Foo {}\n",
        "src/index.ts": 'export * from "./models";\nexport { Foo } from "./c";\n',
        "src/use.ts": 'import { Foo } from "./index";\nnew Foo();\n',
    }
    assert _plan(files, FOO) == {
        ("src/models.ts", 1): "edit",
        ("src/use.ts", 1): "unbound_import",
        ("src/use.ts", 2): "unbound_import",
    }


def test_a_module_read_no_fact_proves_another_bindings_is_the_agents() -> None:
    """`({ Foo } = m)` reads `m.Foo` and writes the variable Foo; `window.Foo` reads a
    global, which a free `Foo` may be too, and `o.Foo` a variable no type is read for,
    which may hold a module: none is proven another binding. `this.Foo` in a class's
    method reads its class's object; in an object literal's method it reads the object,
    which may spread the module."""
    files = {
        "src/models.ts": "export class Foo {}\n",
        "src/use.ts": (
            'import * as m from "./models";\nlet Foo;\n({ Foo } = m);\nFoo;\nwindow.Foo;\n'
            "const o = { a: 1 };\no.Foo;\nclass C {\n  run() { return this.Foo; }\n}\n"
            "export const facade = { ...m, run() { return this.Foo(); } };\n"
        ),
        "src/global.ts": "new Foo();\n",
    }
    assert _plan(files, FOO) == {
        ("src/models.ts", 1): "edit",
        ("src/use.ts", 3): "unbound_import",
        ("src/use.ts", 5): "unbound_import",
        ("src/use.ts", 7): "unbound_import",
        ("src/use.ts", 11): "unbound_import",
        ("src/global.ts", 1): "unbound_import",
    }


@pytest.mark.parametrize(
    ("use", "label"),
    [
        # a root that may hold the module: an untyped variable, an object's member, a
        # parameter
        ("const api = m;\napi.Foo();\n", "unbound_import"),
        ("const s = { m };\ns.m.Foo();\n", "unbound_import"),
        ("function run(x) {\n  x.Foo();\n}\nrun(m);\n", "unbound_import"),
        # what a call returns, whatever its root: a package's import proves only itself
        ('import { vi } from "vitest";\nvi.mocked(m).Foo;\n', "unbound_import"),
        ('import * as lib from "lib";\nlib.wrap(m).Foo;\n', "unbound_import"),
        # a namespace import of a repository module outside the set, which may hand the
        # set's module out in a way the set does not read
        ('import * as o from "./other";\no.Foo;\n', "unbound_import"),
        ('import * as api from "./cjs";\napi.Foo();\n', "unbound_import"),
        # a typed root, and a package's import
        ("const b = new Map();\nb.Foo;\n", ""),
        ("function run(x: Bar) {\n  x.Foo();\n}\n", ""),
        ('import * as lib from "lib";\nlib.Foo;\n', ""),
    ],
)
def test_a_module_read_needs_a_receiver_proven_no_module(use: str, label: str) -> None:
    files = {
        "src/models.ts": "export class Foo {}\n",
        "src/other.ts": "export class Foo {}\n",
        "src/cjs.js": 'module.exports = require("./models");\n',
        "src/use.ts": f'import * as m from "./models";\n{use}',
    }
    line = 1 + next(n for n, text in enumerate(use.splitlines(), 1) if ".Foo" in text)
    sites = {("src/use.ts", line): label} if label else {}
    assert _plan(files, FOO) == {("src/models.ts", 1): "edit", **sites}


@pytest.mark.parametrize("factory", ["({ Foo: jest.fn() })", "({ Foo() {} })"])
def test_an_object_literals_key_of_a_module_targets_name_is_the_agents(factory: str) -> None:
    """A mock factory hands out its module's exports by key: `{ Foo: ... }` and
    `{ Foo() {} }` name a property, which no scope binds to another declaration. An
    export's public name (`export { X as Foo }`) is what the module set reads."""
    files = {
        "src/models.ts": "export class Foo {}\n",
        "src/use.test.ts": (
            f'import {{ Foo }} from "./models";\njest.mock("./models", () => {factory});\n'
        ),
        "src/alias.ts": "const X = 1;\nexport { X as Foo };\n",
    }
    assert _plan(files, FOO) == {
        ("src/models.ts", 1): "edit",
        ("src/use.test.ts", 1): "edit",
        ("src/use.test.ts", 2): "unbound_import",
    }


@pytest.mark.parametrize(
    ("target", "twin"),
    [("src/models.js", "src/models.d.ts"), ("src/models.d.ts", "src/models.js")],
)
def test_a_declaration_twin_the_set_loses_keeps_the_name_for_the_agent(
    target: str, twin: str
) -> None:
    """A JavaScript file and its declaration file without the target's declaration
    tokens: the twin keeps the old name, so the rename is not complete without it."""
    files = {
        "src/models.js": "export class Foo {}\n",
        "src/models.d.ts": "export declare class Foo {}\n",
    }
    foo = Def("src.models::Foo", "Foo", "class", target, 1, 1, ("t",))
    assert _plan(files, foo) == {(target, 1): "edit", (twin, 1): "unbound_import"}


def test_an_enum_body_read_of_a_member_of_the_enum_is_the_agents() -> None:
    """TypeScript reads `Read` in `All = Read | 2` as the member of the merged enum, which
    any declaration of the enum may declare: that read is `rebound_name` whatever the
    target, and its file keeps none of its edits."""
    read = Def("src.models::Read", "Read", "function", "src/models.ts", 1, 1, ("r",))
    files = {
        "src/models.ts": "export function Read() {}\n",
        "src/perm.ts": (
            'import { Read } from "./models";\nenum Perm { Read = 1 }\n'
            "enum Perm { All = Read | 2 }\nRead();\n"
        ),
    }
    assert _plan(files, read, "Grant") == {
        ("src/models.ts", 1): "edit",
        ("src/perm.ts", 1): "file_not_edited",
        ("src/perm.ts", 3): "rebound_name",
        ("src/perm.ts", 4): "file_not_edited",
    }
    owner = Def("src.models::Perm", "Perm", "enum", "src/models.ts", 1, 4, ("p",))
    member = Def("src.models::Perm::Read", "Read", "field", "src/models.ts", 2, 2, ("m",))
    files = {"src/models.ts": "enum Perm {\n  Read = 1,\n  All = Read | 2,\n}\nPerm.Read;\n"}
    assert _plan_member(files, member, owner) == {
        ("src/models.ts", 2): "file_not_edited",
        ("src/models.ts", 3): "rebound_name",
        ("src/models.ts", 5): "file_not_edited",
    }
    # the second body's `Read` is the first's member, and no read of the `const`; the
    # owner two declarations bind is not proven either
    files = {
        "src/models.ts": (
            "enum Perm {\n  Read = 1,\n}\nenum Perm { All = Read | 2 }\nconst Read = 0;\n"
            "Perm.Read;\n"
        )
    }
    assert _plan_member(files, member, owner) == {
        ("src/models.ts", 2): "file_not_edited",
        ("src/models.ts", 4): "rebound_name",
        ("src/models.ts", 6): "dynamic_dispatch",
    }
    # only its own file names a nested target: another file's enum reads its own member
    nested = Def("src.a::outer::Read", "Read", "function", "src/a.ts", 2, 2, ("n",))
    files = {
        "src/a.ts": "export function outer() {\n  function Read() {}\n  Read();\n}\n",
        "src/b.ts": "enum Perm { Read = 1, All = Read | 2 }\n",
    }
    assert _plan(files, nested, "Grant") == {("src/a.ts", 2): "edit", ("src/a.ts", 3): "edit"}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("namespace N { export const Foo = 1; }", "namespace N { export const handlers = [Foo]; }"),
        (
            "namespace A.B { export const Foo = 1; }",
            "namespace A.B { export const handlers = [Foo]; }",
        ),
        (
            "namespace A { export const Foo = 1; }",
            "namespace A.B { export const handlers = [Foo]; }",
        ),
        (
            "namespace A.B { export const Foo = 1; }",
            "namespace A { export namespace B { export const handlers = [Foo]; } }",
        ),
    ],
)
def test_a_namespace_body_read_of_a_name_another_body_binds_is_the_agents(
    first: str, second: str
) -> None:
    """TypeScript merges the bodies of one namespace, however its path is spelled, and
    reads an outer namespace's members inside an inner one, so `Foo` in the second body
    may read the first's, not the import its own scopes resolve it to: that read is
    `rebound_name`, and its file keeps none of its edits."""
    foo = Def("src.models::Foo", "Foo", "function", "src/models.ts", 1, 1, ("f",))
    files = {
        "src/models.ts": "export function Foo() {}\n",
        "src/use.ts": f'import {{ Foo }} from "./models";\n{first}\n{second}\nFoo();\n',
    }
    assert _plan(files, foo) == {
        ("src/models.ts", 1): "edit",
        ("src/use.ts", 1): "file_not_edited",
        ("src/use.ts", 3): "rebound_name",
        ("src/use.ts", 4): "file_not_edited",
    }


def test_a_namespace_member_of_the_name_declares_no_module_target() -> None:
    """A namespace's member, under a plain or a dotted name, is read through the
    namespace: it is another binding than a module-scope definition of its name."""
    files = {
        "src/models.ts": (
            "export function Foo() {}\nnamespace A.B { export function Foo() {} }\n"
            "namespace N { export function Foo() {} }\n"
        )
    }
    foo = Def("src.models::Foo", "Foo", "function", "src/models.ts", 1, 1, ("f",))
    assert _plan(files, foo) == {("src/models.ts", 1): "edit"}
    assert _occs("namespace A.B { export function Foo() {} }\n")[0][2] == "block:A.B"


def test_a_definition_its_module_does_not_export_is_renamed_in_its_file_alone() -> None:
    """`export *` hands out another module's `Foo` beside a declaration no `export`
    names: an import of the name through the file is the agent's, while the file's own
    declaration and reads are renamed."""
    foo = Def("src.models::Foo", "Foo", "function", "src/models.ts", 1, 1, ("f",))
    files = {
        "src/models.ts": (
            'function Foo() {}\nexport function run() { return Foo(); }\nexport * from "./other";\n'
        ),
        "src/other.ts": "export const Foo = 1;\n",
        "src/use.ts": 'import { Foo } from "./models";\nexport const handlers = [Foo];\n',
    }
    assert _plan(files, foo) == {
        ("src/models.ts", 1): "edit",
        ("src/models.ts", 2): "edit",
        ("src/use.ts", 1): "unbound_import",
        ("src/use.ts", 2): "unbound_import",
    }


def test_a_shorthand_edit_keeps_its_key() -> None:
    """`{ foo }` names the property `foo` too, whatever the target's scope."""
    foo = Def("src.m::outer::foo", "foo", "function", "src/m.ts", 2, 2, ("n",))
    files = {
        "src/m.ts": (
            "export function outer() {\n  function foo() {}\n  let o = { foo };\n"
            "  ({ foo } = o);\n}\n"
        )
    }
    assert _sites(files, foo, "bar").edits == {
        "src/m.ts": [(2, 11, 14, "bar"), (3, 12, 15, "foo: bar"), (4, 5, 8, "foo: bar")]
    }


def test_a_type_beside_a_value_of_the_name_is_the_agents() -> None:
    files = {"src/models.ts": "export class Foo {}\nexport interface Foo { x: number }\n"}
    assert set(_plan(files, FOO).values()) == {"rebound_name"}


def test_commonjs_and_a_dynamic_scope_are_the_agents() -> None:
    files = {
        "src/models.ts": "export class Foo {}\n",
        "src/a.js": 'const { Foo } = require("./models");\nnew Foo();\n',
        "src/b.js": "with (o) { Foo; }\n",
        "src/routes.ts": (
            'const lazy = () => import("./models").then((m) => m.Foo);\n'
            'import("./models").then(({ Foo }) => new Foo());\n'
        ),
    }
    assert _plan(files, FOO) == {
        ("src/models.ts", 1): "edit",
        ("src/a.js", 1): "commonjs_module",
        ("src/a.js", 2): "commonjs_module",
        ("src/b.js", 1): "dynamic_scope",
        ("src/routes.ts", 1): "commonjs_module",
        ("src/routes.ts", 2): "commonjs_module",
    }


def test_an_augmentation_is_the_agents() -> None:
    """`declare module "./models"` merges its `interface Foo` into the Foo the module
    exports, and `declare global` into a global one: no fact reads either merge, so every
    occurrence in such a file is a site, whatever its scope binds."""
    files = {
        "src/models.ts": "export class Foo {}\n",
        "src/plugin.ts": (
            'import "./models";\ndeclare module "./models" {\n  interface Foo { extra: string }\n}\n'
        ),
        "src/global.ts": "export {};\ndeclare global {\n  interface Foo { y: number }\n}\n",
    }
    assert _plan(files, FOO) == {
        ("src/models.ts", 1): "edit",
        ("src/plugin.ts", 3): "dynamic_scope",
        ("src/global.ts", 3): "dynamic_scope",
    }


def test_a_method_renames_through_this_and_a_typed_receiver() -> None:
    save = Def("src.models::Foo::save", "save", "function", "src/models.ts", 2, 2, ("s",))
    source = (
        "export class Foo {\n  save() {}\n  run() { this.save(); }\n}\n"
        "const f = new Foo();\nf.save();\nfunction g(x: Foo) { x.save(); }\n"
        "const { save } = f;\n"
        # a `let` may hold another class's object later; its annotation names no one class
        "let h = new Foo();\nif (c) h = new Bar();\nh.save();\n"
        "let u: Foo | Bar = new Foo();\nu.save();\n"
    )
    owner = Def("src.models::Foo", "Foo", "class", "src/models.ts", 1, 4, ("o",))
    assert _plan_member({"src/models.ts": source}, save, owner) == {
        ("src/models.ts", 2): "edit",
        ("src/models.ts", 3): "edit",
        ("src/models.ts", 6): "edit",
        ("src/models.ts", 7): "edit",
        ("src/models.ts", 8): "edit",  # `{ store: save } = f`
        ("src/models.ts", 11): "dynamic_dispatch",
        ("src/models.ts", 13): "dynamic_dispatch",
    }


def _plan_member(files: Mapping[str, str], target: Def, owner: Def) -> dict[tuple[str, int], str]:
    """(path, line) -> each edit's or site's label of renaming the method `target` of
    `owner` to `store`."""
    facts = {
        path: _facts(text, target.name, "store", owner.name, path=path)
        for path, text in files.items()
    }
    family = Family(owner, (), (), (), (), (), True)
    ix = IndexFacts((target,), (target,), (), {}, {}, {}, frozenset(files), frozenset(), family, ())
    found = place(ix, facts)
    assert found is not None and found.scope == "member"
    resolve = resolver(ix.includes, ix.roots, ix.indexed, facts)
    modules = module_set(owner.name, found.owner_decls, facts, resolve, indexed=ix.indexed)
    sites = bind(found, ix, facts, facts.keys(), {}, modules, resolve, "store")
    out = {(p, e[0]): "edit" for p, edits in sites.edits.items() for e in edits}
    return out | {(u.path, u.line): u.cause for u in sites.unresolved}


@pytest.mark.parametrize(
    ("kind", "body", "value", "cause"),
    [
        ("interface", "save(): void;", "make()", "structural_member"),
        ("class", "save() {}", "new Foo()", "dynamic_dispatch"),
    ],
)
def test_a_member_named_by_an_object_literal_or_an_assignment_pattern_is_the_agents(
    kind: str, body: str, value: str, cause: str
) -> None:
    """`{ save }` may be an object of the owner's type, which no fact reads, as
    `{ save: save }`, `{ save() {} }` and `{ get save() {} }` may; `({ save } = f)` reads
    `f.save` through a receiver the plan does not type there."""
    save = Def("src.models::Foo::save", "save", "function", "src/models.ts", 2, 2, ("s",))
    owner = Def("src.models::Foo", "Foo", kind, "src/models.ts", 1, 3, ("o",))
    source = (
        f"export {kind} Foo {{\n  {body}\n}}\n"
        "function make(): Foo {\n  const save = () => {};\n  return { save };\n}\n"
        f"const f = {value};\nlet save;\n({{ save }} = f);\n"
        "const s: Foo = { save() {} };\nconst g = { get save() { return () => {}; } };\n"
    )
    assert _plan_member({"src/models.ts": source}, save, owner) == {
        ("src/models.ts", 2): "edit",
        ("src/models.ts", 6): cause,
        ("src/models.ts", 10): "dynamic_dispatch",
        ("src/models.ts", 11): cause,
        ("src/models.ts", 12): cause,
    }
