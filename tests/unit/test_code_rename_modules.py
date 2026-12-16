"""Import resolution for a rename plan, and the module set of a name: the files that
define or re-export it, grown through re-exports and star imports, with the files it
still has to read."""

from __future__ import annotations

from collections.abc import Set

import pytest

from server.code.domain.declaration import grammar_for, parser_for
from server.code.domain.rename.facts import FileFacts, failed_facts, file_facts
from server.code.domain.rename.limits import MAX_FOLLOW
from server.code.domain.rename.modules import (
    EXTERNAL,
    UNBOUND,
    ModuleSet,
    Resolved,
    module_name,
    module_set,
    resolve_spec,
    resolver,
)

pytest.importorskip("tree_sitter_python")


@pytest.mark.parametrize(
    ("path", "spec", "present", "expected"),
    [
        ("app/use.py", "pkg.models", {"pkg/models.py"}, Resolved("path", "pkg/models.py")),
        ("app/use.py", "pkg", {"pkg/__init__.py"}, Resolved("path", "pkg/__init__.py")),
        ("pkg/sub/a.py", "..models", {"pkg/models.py"}, Resolved("path", "pkg/models.py")),
        ("pkg/a.py", ".", {"pkg/__init__.py"}, Resolved("path", "pkg/__init__.py")),
        ("tests/t.py", "pkg.m", {"src/pkg/m.py"}, Resolved("path", "src/pkg/m.py")),
        # an include whose module only ends with the spec: a root only the ingest knew, or
        # another module of the name (`app/utils/json.py` beside the standard library's)
        ("app/use.py", "pkg.m", {"lib/python/pkg/m.py"}, UNBOUND),
        ("app/use.py", "json", {"app/utils/json.py"}, UNBOUND),
        ("app/use.py", "json", set(), EXTERNAL),
        ("app/use.py", ".gone", {"app/other.py"}, UNBOUND),
        ("pkg/sub/a.py", ".models", {"pkg/models.py"}, UNBOUND),  # that is `..models`
    ],
)
def test_a_python_spec_resolves_through_the_files_includes(
    path: str, spec: str, present: set[str], expected: Resolved
) -> None:
    got = resolve_spec(path, spec, "python", {path: frozenset(present)}, {}, present, ())
    assert got == expected


@pytest.mark.parametrize(
    ("path", "spec", "includes", "indexed", "expected"),
    [
        # inside a package, an absolute import never names a sibling (`from .json import
        # CustomEncoder` put `myapp/json.py` in the includes); a script's directory is a root
        ("myapp/api.py", "json", {"myapp/json.py"}, {"myapp/__init__.py"}, EXTERNAL),
        ("myapp/api.py", "json", {"myapp/json.py"}, set(), Resolved("path", "myapp/json.py")),
        # a dotted name read through a package (`import pkg`, then `pkg.models.Foo`) is the
        # submodule in the package's directory
        (
            "app/use.py",
            "pkg.models",
            {"pkg/__init__.py"},
            {"pkg/models.py"},
            Resolved("path", "pkg/models.py"),
        ),
        (
            "pkg/sub/a.py",
            "..models.sub",
            {"pkg/models/__init__.py"},
            {"pkg/models/sub/__init__.py"},
            Resolved("path", "pkg/models/sub/__init__.py"),
        ),
        # an attribute of a plain module, or what a package binds that is no file
        ("app/use.py", "pkg.models.Foo", {"pkg/models.py"}, {"pkg/__init__.py"}, EXTERNAL),
        ("app/use.py", "pkg.config", {"pkg/__init__.py"}, set(), EXTERNAL),
    ],
)
def test_a_python_spec_resolves_against_the_indexed_paths_as_the_ingest_did(
    path: str, spec: str, includes: set[str], indexed: set[str], expected: Resolved
) -> None:
    got = resolve_spec(
        path, spec, "python", {path: frozenset(includes)}, {}, includes | indexed, ()
    )
    assert got == expected


def test_a_root_the_importers_manifest_declares_resolves_a_spec() -> None:
    includes = {"app/use.py": frozenset({"lib/python/pkg/m.py"})}
    roots = {"app/use.py": ("lib/python",)}
    got = resolve_spec("app/use.py", "pkg.m", "python", includes, roots, includes["app/use.py"], ())
    assert got == Resolved("path", "lib/python/pkg/m.py")


def test_a_module_is_named_without_its_init_or_stub_suffix() -> None:
    assert [module_name(p) for p in ("pkg/__init__.py", "pkg/m.pyi", "src/pkg/m.py")] == [
        "pkg",
        "pkg.m",
        "src.pkg.m",
    ]


def _facts(files: dict[str, str], *names: str) -> dict[str, FileFacts]:
    out = {}
    for path, source in files.items():
        data, grammar = source.encode(), grammar_for(path) or ""
        tree = parser_for(grammar).parse(data)
        out[path] = file_facts(path, "blob", grammar, data, tree, names)
    return out


def _live(facts: dict[str, FileFacts], includes: dict[str, frozenset[str]]) -> frozenset[str]:
    """The indexed paths: every file read, and every file an include names."""
    return frozenset(facts).union(includes, *includes.values())


def _set(
    name: str,
    def_paths: set[str],
    facts: dict[str, FileFacts],
    includes: dict[str, frozenset[str]],
    followed: Set[str] = frozenset(),
    *,
    barrels: bool = False,
) -> ModuleSet:
    """The module set of `name` declared by its module-scope binding tokens in
    `def_paths`, with every file read or named by an include indexed."""
    decls = {
        (path, i)
        for path in def_paths
        for v in facts[path].variables
        if v.scope == 0 and v.name == name
        for i in v.decls
    }
    live = _live(facts, includes)
    resolve = resolver(includes, {}, live, facts)
    return module_set(name, decls, facts, resolve, followed, indexed=live, barrels=barrels)


def _var(facts: dict[str, FileFacts], path: str, line: int) -> tuple[str, int]:
    return path, next(o.var for o in facts[path].occs if o.line == line and o.role == "decl")


def _site(facts: dict[str, FileFacts], path: str, line: int, name: str = "Foo") -> tuple[str, int]:
    """(path, occ index) of the occurrence of `name` on `line`."""
    occs = facts[path].occs
    return path, next(i for i, o in enumerate(occs) if o.line == line and o.name == name)


def test_the_module_set_grows_through_init_star_imports_and_re_exports() -> None:
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "pkg/__init__.py": "from .models import *\n",
        "pkg/api.py": "from .models import Foo\n",
        "app/a.py": "from pkg import Foo\n",
        "app/b.py": "from pkg.api import Foo\n",
        "app/c.py": "def f():\n    from pkg.models import Foo as Foo\n",
        "app/d.py": "from other import Foo\n",
        "app/e.py": "from .gone import Foo as Foo\n",
    }
    includes = {
        "pkg/__init__.py": frozenset({"pkg/models.py"}),
        "pkg/api.py": frozenset({"pkg/models.py"}),
        "app/a.py": frozenset({"pkg/__init__.py"}),
        "app/b.py": frozenset({"pkg/api.py"}),
        "app/c.py": frozenset({"pkg/models.py"}),
    }
    facts = _facts(files, "Foo")
    got = _set("Foo", {"pkg/models.py"}, facts, includes)
    assert got.paths == {
        "pkg/models.py",
        "pkg/__init__.py",
        "pkg/api.py",
        "app/a.py",
        "app/b.py",
    }
    assert got.star_paths == {"pkg/__init__.py"}
    # a function's import binds the target but re-exports nothing
    assert got.import_vars == {
        _var(facts, p, line)
        for p, line in [("pkg/api.py", 1), ("app/a.py", 1), ("app/b.py", 1), ("app/c.py", 2)]
    }
    # `other` is a package outside the repository; `.gone` should be a file and is not
    assert got.unbound_vars == {_var(facts, "app/e.py", 1)}
    assert got.follow == ()


def test_a_re_exporter_without_the_name_is_followed_then_joins_the_set() -> None:
    files = {"pkg/models.py": "class Foo: pass\n", "app/a.py": "from pkg import Foo\n"}
    includes = {
        "app/a.py": frozenset({"pkg/__init__.py"}),
        "pkg/__init__.py": frozenset({"pkg/sub/__init__.py"}),
        "pkg/sub/__init__.py": frozenset({"pkg/models.py"}),
    }
    facts = _facts(files, "Foo")
    # until a barrel is read, an import through it is unbound
    first = _set("Foo", {"pkg/models.py"}, facts, includes)
    assert first.follow == (("pkg/__init__.py", ()),) and not first.import_vars
    assert first.unbound_vars == {_var(facts, "app/a.py", 1)}
    facts |= _facts({"pkg/__init__.py": "from .sub import *\n"}, "Foo")
    second = _set("Foo", {"pkg/models.py"}, facts, includes, {"pkg/__init__.py"})
    assert second.follow == (("pkg/sub/__init__.py", ()),)  # a barrel chain is followed on
    assert second.unbound_vars == {_var(facts, "app/a.py", 1)}
    facts |= _facts({"pkg/sub/__init__.py": "from ..models import *\n"}, "Foo")
    followed = {"pkg/__init__.py", "pkg/sub/__init__.py"}
    third = _set("Foo", {"pkg/models.py"}, facts, includes, followed)
    assert third.follow == () and third.import_vars == {_var(facts, "app/a.py", 1)}


@pytest.mark.parametrize(
    "models", ["class Foo: pass\nfrom .base import *\n", "class Foo: pass\nFoo = wrap(Foo)\n"]
)
def test_a_definition_file_that_may_bind_the_name_again_is_lost(models: str) -> None:
    # its importers may read what the star import or the assignment leaves
    files = {"pkg/models.py": models, "app/a.py": "from pkg.models import Foo\n"}
    includes = {
        "pkg/models.py": frozenset({"pkg/base.py"}),
        "app/a.py": frozenset({"pkg/models.py"}),
    }
    facts = _facts(files, "Foo")
    # the class statement alone declares the target
    decls = {("pkg/models.py", next(i for i, o in enumerate(facts["pkg/models.py"].occs)))}
    live = _live(facts, includes)
    got = module_set("Foo", decls, facts, resolver(includes, {}, live, facts), indexed=live)
    # and so is the importer, which re-exports what it reads, and the stub twin, which
    # declares nothing of its own
    assert not got.paths and not got.defs
    assert got.lost == {"pkg/models.py", "pkg/models.pyi", "app/a.py"}
    assert got.unbound_vars == {_var(facts, "app/a.py", 1)} and got.follow == ()


def test_an_alias_import_is_another_name_for_the_target_and_re_exports_nothing() -> None:
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "app/a.py": "from pkg.models import Foo as Bar\n",
    }
    facts = _facts(files, "Foo", "Bar")
    includes = {"app/a.py": frozenset({"pkg/models.py"})}
    got = _set("Foo", {"pkg/models.py"}, facts, includes)
    assert got.aliases == {_var(facts, "app/a.py", 1)} and not got.import_vars
    assert "app/a.py" not in got.paths


def test_an_alias_beside_a_star_import_of_another_module_is_unproven() -> None:
    # the star import may bind `Bar` after the import does
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "app/a.py": "from pkg.models import Foo as Bar\nfrom other import *\n",
        "app/b.py": "from other import *\ndef f():\n    from pkg.models import Foo as Bar\n",
    }
    facts = _facts(files, "Foo", "Bar")
    includes = {p: frozenset({"pkg/models.py"}) for p in ("app/a.py", "app/b.py")}
    got = _set("Foo", {"pkg/models.py"}, facts, includes)
    assert got.aliases == {_var(facts, "app/b.py", 3)}


@pytest.mark.parametrize("rebinds", ["globals().update(PLUGINS)\n", "exec(SOURCE)\n"])
def test_a_module_that_rebinds_its_globals_is_lost(rebinds: str) -> None:
    # `pkg.models.Foo` may be what the computed binding leaves
    files = {
        "pkg/models.py": f"class Foo: pass\n{rebinds}",
        "app/a.py": "from pkg.models import Foo\n",
    }
    facts = _facts(files, "Foo")
    got = _set("Foo", {"pkg/models.py"}, facts, {"app/a.py": frozenset({"pkg/models.py"})})
    assert not got.paths and "pkg/models.py" in got.lost
    assert got.unbound_vars == {_var(facts, "app/a.py", 1)}


def test_a_stub_twin_is_traced_only_through_declarations_of_its_own() -> None:
    # pkg/models.py hands out a native module's names, which no fact reads
    files = {
        "pkg/models.pyi": "class Foo: ...\n",
        "pkg/models.py": "from pkg._native import *\n",
        "app/a.py": "from pkg.models import Foo\n",
    }
    includes = {"app/a.py": frozenset({"pkg/models.py"})}
    facts = _facts(files, "Foo")
    stub = _set("Foo", {"pkg/models.pyi"}, facts, includes)
    assert stub.defs == {"pkg/models.pyi"} and "pkg/models.py" in stub.lost
    assert stub.unbound_vars == {_var(facts, "app/a.py", 1)} and not stub.import_vars
    # folded into the target, each file is traced on its own terms
    files["pkg/models.py"] = "from pkg._native import Foo\n"
    facts = _facts(files, "Foo")
    both = _set("Foo", {"pkg/models.pyi", "pkg/models.py"}, facts, includes)
    assert both.defs == {"pkg/models.pyi", "pkg/models.py"} and not both.lost
    assert both.import_vars == {_var(facts, "app/a.py", 1)}


def test_a_name_imported_from_two_modules_is_the_target_only_when_both_are() -> None:
    fallback = (
        "try:\n    from {} import dumps\nexcept ImportError:\n    from pkg.json import dumps\n"
    )
    files = {
        "pkg/json.py": "def dumps(): pass\n",
        "pkg/a.py": fallback.format(".json"),
        "app/a.py": fallback.format("rapidjson"),
    }
    includes = {"pkg/a.py": frozenset({"pkg/json.py"}), "app/a.py": frozenset({"pkg/json.py"})}
    facts = _facts(files, "dumps")
    got = _set("dumps", {"pkg/json.py"}, facts, includes)
    assert got.import_vars == {_var(facts, "pkg/a.py", 2)} and "pkg/a.py" in got.paths
    assert got.unbound_vars == {_var(facts, "app/a.py", 2)}


def test_an_import_through_a_file_whose_own_import_is_unbound_is_unbound() -> None:
    # pkg.compat binds `dumps` from rapidjson or from pkg.json: what it exports is not
    # known, nor what the files that re-export it or star-import it export
    files = {
        "pkg/json.py": "def dumps(): pass\n",
        "pkg/compat.py": "try:\n    from rapidjson import dumps\nexcept ImportError:\n"
        "    from pkg.json import dumps\n",
        "pkg/mid.py": "from pkg.compat import dumps\n",
        "pkg/star.py": "from pkg.compat import *\n",
        "app/a.py": "from pkg.compat import dumps\n",
        "app/b.py": "from pkg.mid import dumps\n",
        "app/c.py": "from pkg.star import dumps\n",
        "app/d.py": "import pkg.compat\npkg.compat.dumps()\nfrom pkg.mid import dumps as d\n",
    }
    includes = {
        "pkg/compat.py": frozenset({"pkg/json.py"}),
        "pkg/mid.py": frozenset({"pkg/compat.py"}),
        "pkg/star.py": frozenset({"pkg/compat.py"}),
        "app/a.py": frozenset({"pkg/compat.py"}),
        "app/b.py": frozenset({"pkg/mid.py"}),
        "app/c.py": frozenset({"pkg/star.py"}),
        "app/d.py": frozenset({"pkg/compat.py", "pkg/mid.py"}),
    }
    facts = _facts(files, "dumps")
    got = _set("dumps", {"pkg/json.py"}, facts, includes)
    assert got.paths == {"pkg/json.py"} and not got.import_vars
    assert got.unbound_vars == {
        _var(facts, p, line)
        for p, line in [
            ("pkg/compat.py", 2),
            ("pkg/mid.py", 1),
            ("app/a.py", 1),
            ("app/b.py", 1),
            ("app/c.py", 1),
        ]
    }
    assert got.unbound_sites == {
        _site(facts, "app/d.py", 2, "dumps"),
        _site(facts, "app/d.py", 3, "dumps"),
    }
    assert got.follow == ()


@pytest.mark.parametrize("barrel", ["from .sub import Foo\n", "from .sub import *\n"])
def test_an_import_through_a_barrel_whose_own_import_is_past_the_follow_cap_is_unbound(
    barrel: str,
) -> None:
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "pkg/__init__.py": barrel,
        "app/a.py": "from pkg import Foo\n",
    }
    includes = {
        "pkg/__init__.py": frozenset({"pkg/sub/__init__.py"}),
        "app/a.py": frozenset({"pkg/__init__.py"}),
    }
    facts = _facts(files, "Foo")
    full = {f"x{i}.py" for i in range(MAX_FOLLOW)}
    got = _set("Foo", {"pkg/models.py"}, facts, includes, full)
    own = {_var(facts, "pkg/__init__.py", 1)} if "*" not in barrel else set()
    assert got.follow == () and got.unbound_vars == {_var(facts, "app/a.py", 1), *own}


def test_an_aliased_import_and_a_module_receiver_follow_a_star_barrel() -> None:
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "app/a.py": "import pkg\npkg.Foo()\n",
        "app/b.py": "from pkg import Foo as F\n",
    }
    includes = {
        "app/a.py": frozenset({"pkg/__init__.py"}),
        "app/b.py": frozenset({"pkg/__init__.py"}),
        "pkg/__init__.py": frozenset({"pkg/models.py"}),
    }
    facts = _facts(files, "Foo")
    # unbound until the barrel is read, and when it is past the follow cap
    first = _set("Foo", {"pkg/models.py"}, facts, includes)
    full = {f"x{i}.py" for i in range(MAX_FOLLOW)}
    capped = _set("Foo", {"pkg/models.py"}, facts, includes, full)
    assert first.follow == (("pkg/__init__.py", ()),) and capped.follow == ()
    for got in (first, capped):
        assert got.unbound_sites == {_site(facts, "app/a.py", 2), _site(facts, "app/b.py", 1)}
    facts |= _facts({"pkg/__init__.py": "from .models import *\n"}, "Foo")
    second = _set("Foo", {"pkg/models.py"}, facts, includes, {"pkg/__init__.py"})
    assert "pkg/__init__.py" in second.paths
    assert second.follow == () and not second.unbound_sites


def test_a_module_receiver_asks_for_the_package_it_reads_an_attribute_of() -> None:
    # `models` of `from pkg import models` is what `pkg/__init__.py` binds under the name
    # first: the package is read for it and `__getattr__`, again when read without them
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "app/a.py": "from pkg import models\nmodels.Foo()\n",
    }
    includes = {"app/a.py": frozenset({"pkg/__init__.py", "pkg/models.py"})}
    facts = _facts(files, "Foo")
    asked = (("pkg/__init__.py", ("__getattr__", "models")),)
    assert _set("Foo", {"pkg/models.py"}, facts, includes).follow == asked
    followed = {"pkg/__init__.py"}
    facts |= _facts({"pkg/__init__.py": ""}, "Foo")
    assert _set("Foo", {"pkg/models.py"}, facts, includes, followed).follow == asked
    facts |= _facts({"pkg/__init__.py": ""}, "Foo", "models", "__getattr__")
    assert _set("Foo", {"pkg/models.py"}, facts, includes, followed).follow == ()


def test_an_import_past_the_follow_cap_or_unread_is_unbound() -> None:
    files = {"pkg/models.py": "class Foo: pass\n", "app/a.py": "from pkg import Foo\n"}
    includes = {"app/a.py": frozenset({"pkg/__init__.py"})}
    facts = _facts(files, "Foo")
    full = {f"x{i}.py" for i in range(MAX_FOLLOW)}
    capped = _set("Foo", {"pkg/models.py"}, facts, includes, full)
    unread = _set("Foo", {"pkg/models.py"}, facts, includes, {"pkg/__init__.py"})
    for got in (capped, unread):
        assert got.follow == () and got.unbound_vars == {_var(facts, "app/a.py", 1)}


def test_an_import_through_a_file_that_did_not_parse_is_unbound() -> None:
    files = {"pkg/models.py": "class Foo: pass\n", "app/a.py": "from pkg import Foo\n"}
    includes = {
        "app/a.py": frozenset({"pkg/__init__.py"}),
        "pkg/__init__.py": frozenset({"pkg/models.py"}),
    }
    facts = _facts(files, "Foo")
    facts["pkg/__init__.py"] = failed_facts(
        "pkg/__init__.py", "b", "python", ("Foo",), "parse_failed"
    )
    got = _set("Foo", {"pkg/models.py"}, facts, includes, {"pkg/__init__.py"})
    assert "pkg/__init__.py" not in got.paths and got.follow == ()
    assert got.unbound_vars == {_var(facts, "app/a.py", 1)}


def test_a_star_import_beside_the_files_own_binding_of_the_name_is_unbound() -> None:
    # which of the two `pkg.compat` exports depends on the order of its statements
    files = {
        "pkg/models.py": "class Foo: pass\n",
        "pkg/compat.py": "from pkg.models import *\nclass Foo(Foo): pass\n",
        "app/a.py": "from pkg.compat import Foo\n",
        "app/b.py": "import pkg.compat\npkg.compat.Foo\nfrom pkg.compat import Foo as F\n",
    }
    includes = {
        "pkg/compat.py": frozenset({"pkg/models.py"}),
        "app/a.py": frozenset({"pkg/compat.py"}),
        "app/b.py": frozenset({"pkg/compat.py"}),
    }
    facts = _facts(files, "Foo")
    got = _set("Foo", {"pkg/models.py"}, facts, includes)
    assert got.paths == {"pkg/models.py"} and not got.import_vars
    assert got.star_paths == {"pkg/compat.py"}  # the star import supplies the new name too
    assert got.unbound_vars == {_var(facts, "app/a.py", 1)}
    assert got.unbound_sites == {_site(facts, "app/b.py", 2), _site(facts, "app/b.py", 3)}


def test_the_module_set_grows_through_a_re_export_chain_of_any_depth() -> None:
    # each barrel sorts before the module it re-exports, so each round adds one
    depth = 6
    packages = ["pkg" + "".join(f"/p{i}" for i in range(n)) for n in range(depth)]
    files = {f"{p}/__init__.py": f"from .p{n} import *\n" for n, p in enumerate(packages)}
    files[f"{packages[-1]}/__init__.py"] = "from .m import *\n"
    files[f"{packages[-1]}/m.py"] = "class Foo: pass\n"
    files["app/a.py"] = "from pkg import Foo\n"
    includes = {
        f"{p}/__init__.py": frozenset({f"{p}/p{n}/__init__.py"}) for n, p in enumerate(packages)
    }
    includes[f"{packages[-1]}/__init__.py"] = frozenset({f"{packages[-1]}/m.py"})
    includes["app/a.py"] = frozenset({"pkg/__init__.py"})
    facts = _facts(files, "Foo")
    got = _set("Foo", {f"{packages[-1]}/m.py"}, facts, includes)
    assert {f"{p}/__init__.py" for p in packages} <= got.paths
    assert got.import_vars == {_var(facts, "app/a.py", 1)} and not got.unbound_vars


@pytest.mark.parametrize("own", ["from .a import *\n", "from .a import Foo\n"])
def test_a_barrel_with_another_star_import_is_lost_and_its_module_is_not_followed(
    own: str,
) -> None:
    # pkg.b may bind another Foo, which its later star import exports, whatever reading
    # it shows: facts see neither its `__all__` nor what it sets through `globals()`
    files = {
        "pkg/a.py": "class Foo: pass\n",
        "pkg/__init__.py": f"{own}from .b import *\n",
        "app/use.py": "from pkg import Foo\n",
    }
    includes = {
        "pkg/__init__.py": frozenset({"pkg/a.py", "pkg/b.py"}),
        "app/use.py": frozenset({"pkg/__init__.py"}),
    }
    facts = _facts(files, "Foo")
    for got in (
        _set("Foo", {"pkg/a.py"}, facts, includes),
        _set("Foo", {"pkg/a.py"}, facts | _facts({"pkg/b.py": "x = 1\n"}, "Foo"), includes),
    ):
        assert got.follow == () and "pkg/__init__.py" in got.lost - got.paths
        assert _var(facts, "app/use.py", 1) in got.unbound_vars and not got.import_vars


@pytest.mark.parametrize(
    ("spec", "includes", "indexed", "expected"),
    [
        ("./models", {"src/models.ts"}, set(), Resolved("path", "src/models.ts")),
        # ESM names the emitted file, which the ladder maps back to its source
        ("./models.js", {"src/models.ts"}, set(), Resolved("path", "src/models.ts")),
        ("./lib", {"src/lib/index.ts"}, set(), Resolved("path", "src/lib/index.ts")),
        ("../shared/x", {"shared/x.tsx"}, set(), Resolved("path", "shared/x.tsx")),
        # a relative specifier reads no input but the paths, which the index holds
        ("./models", set(), {"src/models.ts"}, Resolved("path", "src/models.ts")),
        # a `tsconfig` path alias or `baseUrl` only the ingest resolved: the include it
        # names past the alias head, or unbound when it may be several, or one ending
        # with its last segment
        ("@app/models/user", {"src/models/user.ts"}, set(), Resolved("path", "src/models/user.ts")),
        ("@app/models", {"src/app/models.ts"}, set(), Resolved("path", "src/app/models.ts")),
        ("@app/models.js", {"src/models/index.ts"}, set(), Resolved("path", "src/models/index.ts")),
        ("models", {"src/models.ts"}, set(), Resolved("path", "src/models.ts")),
        ("@app/models/user", {"a/models/user.ts", "b/models/user.ts"}, set(), UNBOUND),
        ("@app/models/user", {"src/entities/user.ts"}, set(), UNBOUND),
        # a workspace package's `exports` table maps a subpath into its directory
        ("@acme/shared/query", {"packages/shared/src/q/index.ts"}, set(), UNBOUND),
        ("/src/models", set(), set(), UNBOUND),
        ("$lib/models", set(), set(), UNBOUND),
        ("./gone", set(), {"src/models.ts"}, UNBOUND),
        ("@/models", set(), set(), UNBOUND),
        ("#internal", set(), set(), UNBOUND),
        ("react", set(), set(), EXTERNAL),
        ("node:fs", set(), set(), EXTERNAL),
    ],
)
def test_a_typescript_spec_resolves_through_the_files_includes(
    spec: str, includes: set[str], indexed: set[str], expected: Resolved
) -> None:
    path = "src/use.ts"
    got = resolve_spec(path, spec, "typescript", {path: frozenset(includes)}, {}, indexed, ())
    assert got == expected


@pytest.mark.parametrize(
    ("spec", "written", "includes", "expected"),
    [
        # an npm scope reads as an alias head: the include that ends like the package is
        # the one another specifier names, by its ladder or by its own end
        ("@tanstack/react-query", ["../lib/react-query"], {"src/lib/react-query.ts"}, UNBOUND),
        ("@tanstack/react-query", ["@app/lib/react-query"], {"src/lib/react-query.ts"}, UNBOUND),
        # the index read keeps a file's own includes, not what a barrel it imports forwards
        # (`src/lib/redis.ts` through `../lib`)
        ("redis", ["../lib"], {"src/lib/index.ts"}, EXTERNAL),
        # an include no specifier may name came through an exact alias whose name does not
        # end like its file, which may be this one; one another's end matches is its own
        ("@env", [], {"src/environments/environment.ts"}, UNBOUND),
        ("@acme/shared", [], {"modules/shared/src/index.ts"}, UNBOUND),
        ("react", ["@env"], {"src/environments/environment.ts"}, UNBOUND),
        ("react", ["@app/models"], {"src/models.ts"}, EXTERNAL),
        (
            "@app/models",
            ["@app/api/client", "react"],
            {"src/models.ts", "src/api/client.ts"},
            Resolved("path", "src/models.ts"),
        ),
    ],
)
def test_an_include_another_specifier_may_name_is_no_alias_match(
    spec: str, written: list[str], includes: set[str], expected: Resolved
) -> None:
    path = "src/pages/a.tsx"
    specs = [spec, *written]
    got = resolve_spec(path, spec, "tsx", {path: frozenset(includes)}, {}, set(), specs)
    assert got == expected


TS_MODELS = {"src/models.ts": "export class Foo {}\n"}


def test_the_module_set_grows_through_a_typescript_barrel_and_named_re_exports() -> None:
    files = {
        **TS_MODELS,
        "src/index.ts": 'export * from "./models";\n',
        "src/use.ts": 'import { Foo } from "./index";\n',
        "src/reexp.ts": 'export { Foo } from "./models";\n',
        "src/local.ts": 'import { Foo } from "./models";\nexport { Foo };\n',
        "src/private.ts": 'import { Foo } from "./models";\n',
        "src/renamed.ts": 'import { Foo } from "./models";\nexport { Foo as Baz };\n',
        "src/other.ts": 'import { Foo } from "./elsewhere";\nimport { Foo as F } from "lib";\n',
    }
    facts = _facts(files, "Foo")
    got = _set("Foo", {"src/models.ts"}, facts, {})
    # a module exports an import only under the name an `export` gives it
    assert got.paths == {"src/models.ts", "src/index.ts", "src/reexp.ts", "src/local.ts"}
    assert got.star_paths == {"src/index.ts"}
    assert got.reexports == {_site(facts, "src/reexp.ts", 1)}
    assert got.import_vars == {
        _var(facts, p, 1)
        for p in ("src/use.ts", "src/local.ts", "src/private.ts", "src/renamed.ts")
    }
    assert got.unbound_vars == {_var(facts, "src/other.ts", 1)}  # a relative file that is not
    assert got.follow == ()


def test_a_re_export_through_an_unread_typescript_module_is_followed() -> None:
    files = {
        **TS_MODELS,
        "src/reexp.ts": 'export { Foo } from "./mid";\n',
        "src/use.ts": 'import { Foo } from "./reexp";\n',
    }
    includes = {"src/reexp.ts": frozenset({"src/mid.ts"})}
    facts = _facts(files, "Foo")
    first = _set("Foo", {"src/models.ts"}, facts, includes)
    # until `./mid` is read, the re-export and the import through it are the agent's
    assert first.follow == (("src/mid.ts", ()),)
    assert first.unbound_sites == {_site(facts, "src/reexp.ts", 1)}
    assert first.unbound_vars == {_var(facts, "src/use.ts", 1)}
    facts |= _facts({"src/mid.ts": 'export * from "./models";\n'}, "Foo")
    second = _set("Foo", {"src/models.ts"}, facts, includes, {"src/mid.ts"})
    assert second.follow == () and not second.unbound_sites and not second.unbound_vars
    assert second.paths >= {"src/mid.ts", "src/reexp.ts"}
    assert second.import_vars == {_var(facts, "src/use.ts", 1)}


@pytest.mark.parametrize("barrels", [True, False])
@pytest.mark.parametrize(
    ("holder", "spec", "text"),
    [
        ("src/index.ts", "./index", 'export * from "./models";\nexport * from "./services";\n'),
        # a file of the set whose explicit export will beat what its `export *` hands out
        ("src/models.ts", "./models", 'export class Foo {}\nexport * from "./services";\n'),
    ],
)
def test_an_export_star_beside_the_target_is_followed_when_asked(
    barrels: bool, holder: str, spec: str, text: str
) -> None:
    """For the shadowing check, the set asks for the module named by a barrel's other
    `export *`, or by an `export *` of a file of the set, after the imports; a module
    read so asks for its own in turn (`_pending`)."""
    files = {**TS_MODELS, holder: text, "src/use.ts": f'import {{ Foo }} from "{spec}";\n'}
    includes = {holder: frozenset({"src/models.ts", "src/services/index.ts"} - {holder})}
    facts = _facts(files, "Foo")
    got = _set("Foo", {"src/models.ts"}, facts, includes, barrels=barrels)
    assert got.import_vars == {_var(facts, "src/use.ts", 1)}
    assert got.follow == ((("src/services/index.ts", ()),) if barrels else ())


def test_a_namespace_import_is_the_only_typescript_module_receiver() -> None:
    files = {
        **TS_MODELS,
        "src/use.ts": (
            'import * as m from "./models";\nimport d from "./models";\n'
            "m.Foo;\nd.Foo;\nm.inner.Foo;\n"
        ),
    }
    facts = _facts(files, "Foo")
    got = _set("Foo", {"src/models.ts"}, facts, {})
    # nothing to follow or doubt: `m` is the module, `d` its default export
    assert not got.unbound_sites and got.follow == ()


@pytest.mark.parametrize(
    "export",
    [
        'export { Foo } from "./c";\n',
        'import { X } from "./c";\nexport { X as Foo };\n',
        'export * as Foo from "./c";\n',
    ],
)
def test_a_barrel_with_its_own_export_of_the_name_stays_out_of_the_set(export: str) -> None:
    """An explicit export beats `export *`, so a barrel that exports another binding
    under the name exports no target, and an import through it is the agent's."""
    files = {
        **TS_MODELS,
        "src/c.ts": "export class Foo {}\n",
        "src/index.ts": f'export * from "./models";\n{export}',
        "src/use.ts": 'import { Foo } from "./index";\n',
    }
    facts = _facts(files, "Foo")
    got = _set("Foo", {"src/models.ts"}, facts, {})
    assert got.paths == {"src/models.ts"} and got.star_paths == {"src/index.ts"}
    assert not got.import_vars and got.unbound_vars == {_var(facts, "src/use.ts", 1)}


@pytest.mark.parametrize(
    ("models", "exported"),
    [
        # `export *` hands out the other module's `Foo`: a declaration exports nothing
        # that no `export` names, or that `export default` names `default`
        (
            'function Foo() {}\nexport function run() { return Foo(); }\nexport * from "./other";\n',
            False,
        ),
        ('export default function Foo() {}\nexport * from "./other";\n', False),
        ("function Foo() {}\nconst X = 1;\nexport { X as Foo };\n", False),
        ("function Foo() {}\nexport { Foo };\n", True),
    ],
)
def test_a_definition_file_starts_the_set_only_when_its_module_exports_the_name(
    models: str, exported: bool
) -> None:
    """An import of the name through a definition file whose module does not export the
    target under it is the agent's; the set still traces the file's own binding."""
    files = {
        "src/models.ts": models,
        "src/other.ts": "export const Foo = 1;\n",
        "src/use.ts": 'import { Foo } from "./models";\nexport const handlers = [Foo];\n',
    }
    facts = _facts(files, "Foo")
    got = _set("Foo", {"src/models.ts"}, facts, {})
    use = {_var(facts, "src/use.ts", 1)}
    assert got.defs == {"src/models.ts"}
    assert ("src/models.ts" in got.paths, "src/models.ts" in got.lost) == (exported, not exported)
    assert (got.import_vars, got.unbound_vars) == ((use, set()) if exported else (set(), use))


@pytest.mark.parametrize(
    ("defined", "files", "traced"),
    [
        # a declaration file types the JavaScript file beside it: one without the
        # target's declaration tokens is lost, whichever declares it
        ({"src/models.js"}, {"src/models.js", "src/models.d.ts"}, {"src/models.js"}),
        ({"src/models.mjs"}, {"src/models.mjs", "src/models.d.mts"}, {"src/models.mjs"}),
        # ... and a declaration file's importers run its JavaScript twin
        ({"src/models.d.ts"}, {"src/models.js", "src/models.d.ts"}, set()),
        ({"src/models.d.ts"}, {"src/models.d.ts"}, {"src/models.d.ts"}),
        (
            {"src/models.js", "src/models.d.ts"},
            {"src/models.js", "src/models.d.ts"},
            {"src/models.js", "src/models.d.ts"},
        ),
    ],
)
def test_a_javascript_file_and_its_declaration_file_are_twins(
    defined: set[str], files: set[str], traced: set[str]
) -> None:
    """An import resolves to the declaration file before the JavaScript file, and is
    the agent's when the set loses the one it names."""
    sources = {
        **{p: "export declare class Foo {}\n" for p in files if ".d." in p},
        **{p: "export class Foo {}\n" for p in files if ".d." not in p},
        "src/use.ts": 'import { Foo } from "./models";\n',
    }
    facts = _facts(sources, "Foo")
    got = _set("Foo", defined, facts, {"src/use.ts": frozenset(files)})
    assert got.defs == traced and files - traced <= got.lost
    use = {_var(facts, "src/use.ts", 1)}
    named = next(p for p in sorted(files) if p.endswith((".d.ts", ".mjs")))
    assert (got.import_vars, got.unbound_vars) == (
        (use, set()) if named in traced else (set(), use)
    )
