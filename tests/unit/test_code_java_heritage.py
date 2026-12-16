"""Java inheritance: `lang_java.heritage_sites` reads each type's `extends` / `implements`
names with their written chain, and `heritage_edges` binds them as `inherits` edges under
F1 (`jvm_imports.TypeOrigins`): same file 1.0, 0.6 for the one candidate declared in a
file the name can come from, nothing for a library, `java.lang` or ambiguous name, and no
file at all when the tree has a syntax error."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import ingest_edges
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.domain.extract import lang_java
from server.code.domain.extract.edges_treesitter import extract_edges_and_misses
from server.code.domain.extract.lang_java import heritage_edges, heritage_sites, parse_java
from server.code.domain.extract.name_scope import gate_name_table
from server.code.domain.extract.treesitter import ParsedFile
from tests.unit.lane_walks import NameRepo, edge_rows, name_table

pytest.importorskip("tree_sitter_java")

PATH = "src/main/java/com/acme/a/T.java"
T = "src.main.java.com.acme.a.T"
Row = tuple[str, str, str]


def _pf(src: str, path: str = PATH, includes: tuple[str, ...] = ()) -> ParsedFile:
    pf = parse_java(path, src.encode())
    pf.includes = list(includes)
    return pf


def _cand(qn: str, kind: str = "class") -> Row:
    return (f"id:{qn}", qn, kind)


def _edges(
    pf: ParsedFile, others: tuple[Row, ...] = (), present: tuple[str, ...] = ()
) -> set[tuple[str, str, str, float]]:
    """The file's `inherits` edges over its own symbols and `others`, gated to Java as the
    edge stage gates them."""
    table = name_table(pf)
    for row in others:
        table.setdefault(row[1].rsplit("::", 1)[-1].rsplit(".", 1)[-1], []).append(row)
    gated = gate_name_table(table, "java")
    return edge_rows(heritage_edges(pf, heritage_sites(pf), gated, set(present)))


def _chains(pf: ParsedFile) -> list[tuple[str, str]]:
    return [(s.base, s.chain) for s in heritage_sites(pf).sites]


def _owners(pf: ParsedFile) -> list[str]:
    return [pf.symbols[s.owner].qualified_name for s in heritage_sites(pf).sites]


def _inherits(src: str, dst: str, conf: float) -> tuple[str, str, str, float]:
    return ("inherits", src, dst, conf)


def test_extends_and_implements_in_one_file_bind_at_1() -> None:
    pf = _pf("package com.acme.a;\nclass A {} interface I {} class B extends A implements I {}")
    assert _edges(pf) == {
        _inherits(f"{T}::B", f"{T}::A", 1.0),
        _inherits(f"{T}::B", f"{T}::I", 1.0),
    }


def test_interface_extends_lists() -> None:
    pf = _pf("package com.acme.a;\ninterface J extends I, K {}")
    assert heritage_sites(pf).sites == [
        (2, "I", "heritage", 0, "I", 0),
        (2, "K", "heritage", 0, "K", 0),
    ]


def test_generics_and_upper_case_qualifiers_reduce_to_the_last_name() -> None:
    pf = _pf(
        "class C extends Base<T> implements Outer.Inner {}\n"
        "class MyAdapter extends RecyclerView.Adapter<MyAdapter.ViewHolder> {}\n"
        "class D extends Outer<String>.Inner {}\n"
    )
    # type arguments are never read, at any level
    assert _chains(pf) == [
        ("Base", "Base"),
        ("Inner", "Outer.Inner"),
        ("Adapter", "RecyclerView.Adapter"),
        ("Inner", "Outer.Inner"),
    ]


def test_a_package_qualified_base_is_no_site() -> None:
    assert (
        heritage_sites(_pf("class C extends org.lib.Base implements p.q.I<String> {}")).sites == []
    )


def test_enum_and_record_heritage() -> None:
    pf = _pf("package com.acme.a;\nenum E implements I { A }\nrecord R(int a) implements I {}")
    assert _owners(pf) == [f"{T}::E", f"{T}::R"]


def test_owner_index_matches_the_type_symbol() -> None:
    pf = _pf(
        "package com.acme.a;\n"
        "class Outer {\n"
        "  void f() { class Local extends Base {} }\n"
        "}\n"
        "class P extends Base {} class Q extends Base {}\n"
    )
    assert _owners(pf) == [f"{T}::Outer.Local", f"{T}::P", f"{T}::Q"]
    assert [s.line for s in heritage_sites(pf).sites] == [3, 5, 5]


def test_own_package_base_binds_at_0_6() -> None:
    pf = _pf("package com.acme.a;\nclass T extends Base {}")
    base = _cand("src.main.java.com.acme.a.Base::Base")
    present = ("src/main/java/com/acme/a/Base.java",)
    assert _edges(pf, (base,), present) == {_inherits(f"{T}::T", base[1], 0.6)}
    assert _edges(pf, (base,)) == set()


def test_f1_a_library_import_binds_nothing() -> None:
    src = (
        "package com.acme.a;\n"
        "import org.springframework.data.repository.CrudRepository;\n"
        "interface UserCrud extends CrudRepository<User, Long> {}\n"
    )
    legacy = _cand("src.main.java.com.acme.legacy.CrudRepository::CrudRepository", "interface")
    spring_path = "src/main/java/org/springframework/data/repository/CrudRepository.java"
    spring = _cand(
        "src.main.java.org.springframework.data.repository.CrudRepository::CrudRepository",
        "interface",
    )
    present = ("src/main/java/com/acme/legacy/CrudRepository.java", spring_path)
    assert _edges(_pf(src), (legacy,), present) == set()
    # a repository that is the library resolves the import to its own file
    pf = _pf(src, includes=(spring_path,))
    assert _edges(pf, (legacy, spring), present) == {_inherits(f"{T}::UserCrud", spring[1], 0.6)}


def test_f1_java_lang_names_bind_nothing_unless_declared_or_imported() -> None:
    own = _cand("src.main.java.com.acme.a.Comparable::Comparable", "interface")
    present = ("src/main/java/com/acme/a/Comparable.java",)
    pf = _pf("package com.acme.a;\nclass T implements Comparable<T> {}")
    assert _edges(pf, (own,), present) == set()
    pf = _pf("package com.acme.a;\ninterface Comparable {}\nclass T implements Comparable<T> {}")
    assert _edges(pf) == {_inherits(f"{T}::T", f"{T}::Comparable", 1.0)}
    process = _cand("src.main.java.com.acme.Process::Process")
    pf = _pf(
        "package com.acme.a;\nimport com.acme.Process;\nclass T extends Process {}",
        includes=("src/main/java/com/acme/Process.java",),
    )
    assert _edges(pf, (process,)) == {_inherits(f"{T}::T", process[1], 0.6)}


def test_ambiguous_bases_bind_nothing() -> None:
    pf = _pf("package com.acme.a;\nclass T extends Base {}")
    java = _cand("src.main.java.com.acme.a.Base::Base")
    kotlin = _cand("src.main.kotlin.com.acme.a.Base::Base")
    present = ("src/main/java/com/acme/a/Base.java", "src/main/kotlin/com/acme/a/Base.kt")
    assert _edges(pf, (java, kotlin), present) == set()
    assert _edges(pf, (java, kotlin), present[:1]) == {_inherits(f"{T}::T", java[1], 0.6)}


class _Nameless:
    """A type node whose `name` field error recovery left out, around a parsed one: no
    source of the pinned grammar gives one, so the walk's branch is driven through it."""

    def __init__(self, node: Any) -> None:
        self._node = node

    def child_by_field_name(self, field: str) -> Any:
        return None if field == "name" else self._node.child_by_field_name(field)

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._node, attr)


def test_truncated_source_still_yields_sites_before_the_break() -> None:
    helper = _cand("src.main.java.com.acme.a.Helper::Helper")
    present = ("src/main/java/com/acme/a/Helper.java",)
    pf = _pf(
        "package com.acme.a;\n"
        "class Base {} class A extends Base {} class B extends Helper { void f() {"
    )
    assert pf.tree is not None and pf.tree.root_node.has_error
    assert _chains(pf) == [("Base", "Base"), ("Helper", "Helper")]
    # the tree has an error, so F1 allows no file: only the same-file base binds
    assert _edges(pf, (helper,), present) == {_inherits(f"{T}::A", f"{T}::Base", 1.0)}

    # a type node without a name owns no site; the types nested in it still do, unless it
    # has a base: no qualified name tells which types are declared inside it
    def nameless(src: str) -> list[str]:
        pf = _pf(src)
        assert pf.tree is not None
        root = pf.tree.root_node
        kids = [_Nameless(c) if c.type == "class_declaration" else c for c in root.named_children]
        pf.tree = SimpleNamespace(root_node=SimpleNamespace(named_children=kids, type=root.type))
        return _owners(pf)

    inner = "{ static class Inner extends Base {} }"
    assert nameless(f"package com.acme.a;\nclass Outer {inner}") == [f"{T}::Outer.Inner"]
    assert nameless(f"package com.acme.a;\nclass Outer extends Base {inner}") == []


def _tree_row(src: str) -> ParsedFile:
    pf = _pf(src, path="src/main/java/com/acme/app/X.java")
    assert pf.tree is not None and pf.tree.root_node.has_error
    return pf


def _import_holds(pf: ParsedFile, dotted: str) -> bool:
    assert pf.tree is not None
    stack = [pf.tree.root_node]
    while stack:
        n = stack.pop()
        if n.type == "import_declaration" and dotted in n.text.decode():
            return True
        stack.extend(n.children)
    return False


def test_f1_allows_no_file_on_a_tree_with_an_error() -> None:
    x = "src.main.java.com.acme.app.X"
    app_base = _cand("src.main.java.com.acme.app.Base::Base")
    other_path = "src/main/java/com/acme/other/Base.java"
    other_base = _cand("src.main.java.com.acme.other.Base::Base")
    present = ("src/main/java/com/acme/app/Base.java", other_path)
    # a template comment line turns the import into an expression: no import is read
    pf = _tree_row(
        "package com.acme.app;\n<#-- generated -->\nimport com.acme.other.Base;\n"
        "class X extends Base {}\n"
    )
    assert pf.tree is not None and not _import_holds(pf, "com.acme.other.Base")
    cls = [c for c in pf.tree.root_node.children if c.type == "class_declaration"]
    assert len(cls) == 1 and not cls[0].has_error
    assert _edges(pf, (app_base,), present) == set()  # rule 3 would bind app's Base at 0.6
    # recovery puts the second import and the class inside a `block` child of the root
    pf = _tree_row(
        "package com.acme.app; import ${groupId}.Bar; import com.acme.other.Base; "
        "class X extends Base {}"
    )
    pf.includes = [other_path]
    assert pf.tree is not None
    block = [c for c in pf.tree.root_node.children if c.type == "block"]
    assert len(block) == 1
    inside = [c.type for c in block[0].children]
    assert "import_declaration" in inside and "class_declaration" in inside
    assert _edges(pf, (app_base, other_base), present) == set()
    # the same-file rung is untouched by the rule
    pf = _tree_row(
        "package com.acme.app;\nclass Base {}\nclass X extends Base {}\n"
        "class Z { void f() { int x = ; } }\n"
    )
    assert _edges(pf, (app_base,), present) == {_inherits(f"{x}::X", f"{x}::Base", 1.0)}


def test_pf_inherits_stays_empty_and_the_stamped_walker_adds_no_heritage() -> None:
    pf = _pf("package com.acme.a;\nclass A {} class B extends A implements I {}")
    assert pf.inherits == []
    edges, _ = extract_edges_and_misses(pf, gate_name_table(name_table(pf), "java"))
    assert not [e for e in edges if e.edge_kind == "inherits"]


def test_f1_a_library_wildcard_binds_nothing() -> None:
    legacy = _cand("src.main.java.com.acme.legacy.CrudRepository::CrudRepository", "interface")
    present = ("src/main/java/com/acme/legacy/CrudRepository.java",)
    pf = _pf(
        "package com.acme.a;\nimport org.springframework.data.repository.*;\n"
        "interface AccountCrud extends CrudRepository<User, Long> {}\n"
    )
    assert _edges(pf, (legacy,), present) == set()
    other = _cand("src.main.java.com.acme.other.AbstractList::AbstractList")
    pf = _pf("package com.acme.a;\nimport java.util.*;\nclass L<T> extends AbstractList<T> {}")
    assert _edges(pf, (other,), ("src/main/java/com/acme/other/AbstractList.java",)) == set()


def test_f1_a_repository_wildcard_binds_its_package() -> None:
    other = _cand("src.main.java.com.acme.other.Helper::Helper")
    third = _cand("src.main.java.com.acme.third.Helper::Helper")
    present = (
        "src/main/java/com/acme/other/Helper.java",
        "src/main/java/com/acme/third/Helper.java",
    )
    pf = _pf("package com.acme.a;\nimport com.acme.other.*;\nclass T extends Helper {}")
    assert _edges(pf, (other, third), present) == {_inherits(f"{T}::T", other[1], 0.6)}


def test_f1_another_language_of_the_same_name_binds_nothing() -> None:
    ts = _cand("packages.web.src.Base::Base")
    py = _cand("app.models::Base")
    present = ("packages/web/src/Base.ts", "app/models.py")
    pf = _pf("package com.acme.a;\nclass T extends Base {}")
    assert _edges(pf, (ts, py), present) == set()
    java = _cand("src.main.java.com.acme.a.Base::Base")
    present = (*present, "src/main/java/com/acme/a/Base.java")
    assert _edges(pf, (ts, py, java), present) == {_inherits(f"{T}::T", java[1], 0.6)}


def test_f1_static_imports() -> None:
    types_path = "src/main/java/com/acme/util/Types.java"
    inner = _cand("src.main.java.com.acme.util.Types::Types.Inner")
    pf = _pf(
        "package com.acme.a;\nimport static com.acme.util.Types.Inner;\nclass T extends Inner {}",
        includes=(types_path,),
    )
    assert _edges(pf, (inner,), (types_path,)) == {_inherits(f"{T}::T", inner[1], 0.6)}
    # through the class wildcard's upper-case parent
    pf = _pf("package com.acme.a;\nimport static com.acme.util.Types.*;\nclass T extends Inner {}")
    assert _edges(pf, (inner,), (types_path,)) == {_inherits(f"{T}::T", inner[1], 0.6)}


def test_a_qualified_base_binds_only_its_written_chain() -> None:
    pf = _pf(
        "package com.acme.a;\nimport androidx.recyclerview.widget.RecyclerView;\n"
        "class MyAdapter extends RecyclerView.Adapter<MyAdapter.ViewHolder> {\n"
        "  static class ViewHolder extends RecyclerView.ViewHolder {}\n"
        "  static class HeaderHolder extends RecyclerView.ViewHolder {}\n"
        "}\n"
    )
    assert _edges(pf) == set()
    pf = _pf(
        "package com.acme.a;\nimport java.util.Map;\nclass Entry {}\n"
        "class Pair<K, V> implements Map.Entry<K, V> {}\n"
    )
    assert _edges(pf) == set()
    pf = _pf(
        "package com.acme.a;\nclass Outer { static class Inner {} }\nclass C extends Outer.Inner {}"
    )
    assert _edges(pf) == {_inherits(f"{T}::C", f"{T}::Outer.Inner", 1.0)}
    outer_inner = _cand("src.main.java.com.acme.a.Outer::Outer.Inner")
    inner = _cand("src.main.java.com.acme.a.Inner::Inner")
    present = ("src/main/java/com/acme/a/Outer.java", "src/main/java/com/acme/a/Inner.java")
    pf = _pf("package com.acme.a;\nclass C extends Outer.Inner {}")
    assert _edges(pf, (outer_inner, inner), present) == {_inherits(f"{T}::C", outer_inner[1], 0.6)}
    # a Kotlin member is spelled after a further `::`, read as `.`
    kotlin = _cand("src.main.kotlin.com.acme.a.Outer::Outer::Inner")
    present = ("src/main/kotlin/com/acme/a/Outer.kt",)
    assert _edges(pf, (kotlin,), present) == {_inherits(f"{T}::C", kotlin[1], 0.6)}
    # a class's on-demand import opens only its own member types: a type nested deeper is
    # no base, nor is one nested in an own-package file's other type
    deep = _cand("src.main.java.com.acme.model.Events::Events.Order.Handler", "interface")
    pf = _pf(
        "package com.acme.a;\nimport com.acme.model.Events.*;\nimport org.lib.handlers.*;\n"
        "class X implements Handler {}"
    )
    assert _edges(pf, (deep,), ("src/main/java/com/acme/model/Events.java",)) == set()
    nested = _cand("src.main.kotlin.com.acme.a.Foo::Bar::Foo")
    pf = _pf("package com.acme.a;\nclass C extends Foo {}")
    assert _edges(pf, (nested,), ("src/main/kotlin/com/acme/a/Foo.kt",)) == set()
    # a top-level type of a file named after another is not the member an import names
    types_path = "src/main/java/com/acme/util/Types.java"
    top = _cand("src.main.java.com.acme.util.Types::Inner")
    pf = _pf(
        "package com.acme.a;\nimport com.acme.util.Types.Inner;\nclass T extends Inner {}",
        includes=(types_path,),
    )
    assert _edges(pf, (top,), (types_path,)) == set()
    # the member type an import names, under the outer class it names
    mid_inner = _cand("src.main.java.com.acme.util.Types::Types.Mid.Inner")
    pf = _pf(
        "package com.acme.a;\nimport com.acme.util.Types.Mid;\nclass T extends Mid.Inner {}",
        includes=(types_path,),
    )
    assert _edges(pf, (mid_inner,), (types_path,)) == {_inherits(f"{T}::T", mid_inner[1], 0.6)}


def test_a_heritage_failure_keeps_the_call_edges(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(pf: ParsedFile) -> list[Any]:
        raise RuntimeError("heritage walk broke")

    monkeypatch.setattr(lang_java, "heritage_sites", boom)
    pf = _pf(
        "package com.acme.a;\nclass Base { void run() {} }\n"
        "class A extends Base { void go() { run(); } }\n"
    )
    stats = FileIngestStats(path=PATH)
    repo: Any = NameRepo(name_table(pf))
    with caplog.at_level(logging.WARNING, logger="loom.code_index.ingest"):
        edges, _ = asyncio.run(ingest_edges._derive_edges(repo, "o", "n", pf, PATH, stats))
    assert edge_rows(edges) == {("calls", f"{T}::A.go", f"{T}::Base.run", 1.0)}
    assert stats.error == ""
    warned = [r for r in caplog.records if "Java heritage failed" in r.getMessage()]
    assert len(warned) == 1


class _PathsRepo(NameRepo):
    """`NameRepo` with the live path read the heritage pass makes, counted."""

    def __init__(self, table: dict[str, list[tuple[str, str, str]]]) -> None:
        super().__init__(table)
        self.path_reads = 0

    async def live_path_set(self, org: str, ns: str) -> set[str]:
        self.path_reads += 1
        return set()


@pytest.mark.parametrize(
    ("src", "asked"),
    [
        # `Node` binds only inside `Outer`, which may inherit a member of that name
        ("class Outer extends Base { static class Inner extends Node {} }", ["Base"]),
        # every site sits under a type with a base: no read at all
        ("class Outer extends org.lib.Base { static class Inner extends Node {} }", []),
    ],
)
def test_the_heritage_pass_reads_candidates_only_for_bases_that_bind_across_files(
    src: str, asked: list[str]
) -> None:
    pf = _pf(f"package com.acme.a;\n{src}")
    repo: Any = _PathsRepo({})
    edges = asyncio.run(ingest_edges._java_heritage_edges(repo, "o", "n", pf))
    assert edges == [] and repo.asked == asked and repo.path_reads == len(asked)


def test_heritage_sites_follow_the_declaration_order() -> None:
    pf = _pf("package com.acme.a;\nclass A { class B {} } class C { class B extends A {} }")
    assert _owners(pf) == [f"{T}::C.B"]
    assert _edges(pf) == {_inherits(f"{T}::C.B", f"{T}::A", 1.0)}


def test_an_unqualified_base_binds_a_same_file_type_only_in_scope() -> None:
    listener_path = "src/main/java/com/acme/events/Listener.java"
    listener = _cand("src.main.java.com.acme.events.Listener::Listener", "interface")
    pf = _pf(
        "package com.acme.a;\nimport com.acme.events.Listener;\n"
        "class Outer { interface Listener {} }\nclass Impl implements Listener {}\n",
        includes=(listener_path,),
    )
    assert _edges(pf, (listener,), (listener_path,)) == {_inherits(f"{T}::Impl", listener[1], 0.6)}
    pf = _pf(
        "package com.acme.a;\n"
        "class Outer { static class Base {} static class Mid { static class Impl extends Base {} } }"
    )
    assert _edges(pf) == {_inherits(f"{T}::Outer.Mid.Impl", f"{T}::Outer.Base", 1.0)}
    node = _cand("src.main.java.com.acme.a.Node::Node")
    pf = _pf("package com.acme.a;\nclass A { static class Node {} }\nclass B extends Node {}")
    assert _edges(pf, (node,), ("src/main/java/com/acme/a/Node.java",)) == {
        _inherits(f"{T}::B", node[1], 0.6)
    }
    # not valid Java: a type's own members are not in scope in its heritage clause
    pf = _pf("package com.acme.a;\nclass T extends N { static class N {} }")
    assert _edges(pf) == set()
    # a local class is in scope only in its block, whatever member spelling it has
    imports = "package com.acme.a;\nimport com.acme.events.Listener;\n"

    def local(body: str) -> set[tuple[str, str, str, float]]:
        return _edges(_pf(imports + body, includes=(listener_path,)), (listener,), (listener_path,))

    assert local(
        "class Outer { void f() { class Listener {} } static class Impl implements Listener {} }"
    ) == {_inherits(f"{T}::Outer.Impl", listener[1], 0.6)}
    assert local("class Outer { void f() { class Impl implements Listener {} } }") == {
        _inherits(f"{T}::Outer.Impl", listener[1], 0.6)
    }
    # a local class's base named like a local class may be that one: no edge
    assert (
        local("class Outer { void f() { class Listener {} class Impl implements Listener {} } }")
        == set()
    )
    # a member and a local class of one qualified name are one symbol, the member in scope
    assert local(
        "class Outer { static class Listener {} void f() { class Listener {} }\n"
        "  static class Impl implements Listener {} }"
    ) == {_inherits(f"{T}::Outer.Impl", f"{T}::Outer.Listener", 1.0)}
    # of another kind they are two symbols: the edge lands on the member's id, also when
    # the local class comes first
    pf = _pf(
        "package com.acme.a;\nclass Outer { void f() { class Listener {} } interface Listener {}\n"
        "  static class Impl implements Listener {} }"
    )
    member = next(s for s in pf.symbols if s.name == "Listener" and s.kind == "interface")
    edges = heritage_edges(pf, heritage_sites(pf), gate_name_table(name_table(pf), "java"), set())
    assert [(e.from_qualified_name, e.to_symbol_id, e.confidence) for e in edges] == [
        (f"{T}::Outer.Impl", member.id, 1.0)
    ]
    # a member of an enum constant's body is in no scope of the enum's own members
    assert (
        _edges(_pf("package com.acme.a;\nenum E { A { class X {} }; static class Y extends X {} }"))
        == set()
    )


def test_local_types_are_the_types_off_the_member_path() -> None:
    pf = _pf(
        "package com.acme.a;\n"
        "enum E { A { class X {} }; static class Y {} }\n"
        "class S { void f(int k) { switch (k) { case 1: class L {} }\n"
        "  Runnable r = () -> { class M {} }; Object o = new Object() { class N { class O {} } }; }\n"
        "  static { class P {} } { class Q {} } S() { class R {} }\n"
        "  record Rec(int a) { Rec { class U {} } } interface I { class V {} } }\n"
    )
    local = {"E.X", "S.L", "S.M", "S.N", "S.N.O", "S.P", "S.Q", "S.R", "S.Rec.U"}
    assert heritage_sites(pf).local_types == {(f"{T}::{q}", "class") for q in local}


def test_under_a_type_with_a_base_a_base_binds_only_inside_that_type() -> None:
    # the enclosing `Tree` may inherit a member `Node` from `AbstractTree`, which Java
    # binds before the `Node` of `Graph`
    pf = _pf(
        "package com.acme.a;\nclass Graph { static class Node {}\n"
        "  static class Tree extends AbstractTree { static class Leaf extends Node {} } }"
    )
    assert _edges(pf) == set()
    # `Entry` is the `Map.Entry` that `LruMap` inherits through `AbstractMap`, not the
    # own package's
    cache = "src/main/java/com/acme/cache/"
    entry = _cand("src.main.java.com.acme.cache.Entry::Entry", "interface")
    pf = _pf(
        "package com.acme.cache;\nimport java.util.AbstractMap;\n"
        "class LruMap<K, V> extends AbstractMap<K, V> {\n"
        "  static class Node<K, V> implements Entry<K, V> {} }",
        path=f"{cache}LruMap.java",
    )
    assert _edges(pf, (entry,), (f"{cache}Entry.java",)) == set()
    # a type declared inside the innermost such type hides what it inherits
    pf = _pf(
        "package com.acme.a;\nclass Graph extends Base { static class Node {}\n"
        "  static class Mid { static class Leaf extends Node {} }\n"
        "  void f() { class Local extends Node {} } }"
    )
    assert _edges(pf) == {
        _inherits(f"{T}::Graph.Mid.Leaf", f"{T}::Graph.Node", 1.0),
        _inherits(f"{T}::Graph.Local", f"{T}::Graph.Node", 1.0),
    }
    # an anonymous class inherits its supertype's member types and has no qualified name
    pf = _pf(
        "package com.acme.a;\nclass X {}\n"
        "class C { Object o = new Object() { void g() { class L extends X {} } }; }\n"
        "enum E { A { class M extends X {} } }"
    )
    assert heritage_sites(pf).sites == []
