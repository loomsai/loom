"""Java: classes, interfaces, enums, records, methods, imports, and the SQL the file
runs.

The fast-tier parse of a `.java` file — type declarations as `class` / `interface` / `enum`
/ `record`, methods and constructors as `function` symbols qualified `<pkg
path>::<Class>.<method>`, imports as include specifiers resolved by `jvm_imports`, and the
`extends` / `implements` names bound as `inherits` edges after resolution (`heritage_edges`,
under `jvm_imports.TypeOrigins`) — plus the SQL islands: the argument of a JDBC
(`prepareStatement`, `executeQuery`, `executeUpdate`, `execute`, `addBatch`), Spring
`JdbcTemplate` (`query`, `queryForObject`, `queryForList`, `update`, `batchUpdate`), JPA
(`createQuery`, `createNativeQuery`) or jOOQ (`fetch`, `execute`, `resultQuery`) client
method (`JAVA_CLIENT_METHODS`), the value of a `@Query` / `@NativeQuery` / MyBatis `@Select`
`@Insert` `@Update` `@Delete` annotation (`JAVA_SQL_ANNOTATIONS`), `String.format` with
`%s` holes, `+` concatenation, text blocks, and bare SQL-shaped literals. Outside the
extractor stamp with the other lane parsers.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, NamedTuple

from server.code.domain.extract import bounded_parse, jvm_imports
from server.code.domain.extract.edges_treesitter import Edge
from server.code.domain.extract.lane_tree import SITE_HERITAGE
from server.code.domain.extract.lane_units import SiteRule, bind_sites, lane_symbols
from server.code.domain.extract.lang_code_islands import CodeSqlUnits, IslandGrammar, code_sql_units
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.treesitter import ParsedFile, Symbol, node_text

LANG_JAVA = "java"

JAVA_CLIENT_METHODS: dict[str, str] = {
    # JDBC
    "prepareStatement": "",
    "prepareCall": "",
    "executeQuery": "",
    "executeUpdate": "",
    "execute": "",
    "executeLargeUpdate": "",
    "addBatch": "",
    "nativeSQL": "",
    # Spring JdbcTemplate / NamedParameterJdbcTemplate
    "query": "",
    "queryForObject": "",
    "queryForList": "",
    "queryForMap": "",
    "queryForRowSet": "",
    "queryForStream": "",
    "update": "",
    "batchUpdate": "",
    # JPA / Hibernate
    "createQuery": "",
    "createNativeQuery": "",
    "createNamedQuery": "",
    "createSQLQuery": "",
    # jOOQ / R2DBC / clickhouse-java
    "fetch": "",
    "fetchOne": "",
    "fetchAny": "",
    "resultQuery": "",
    "sql": "",
    "executeAndWait": "clickhouse",
    "queryAll": "clickhouse",
    "queryRecords": "clickhouse",
}
JAVA_SQL_ANNOTATIONS: dict[str, str] = {
    "Query": "",
    "NativeQuery": "",
    "Select": "",
    "Insert": "",
    "Update": "",
    "Delete": "",
    "SqlQuery": "",
    "SqlUpdate": "",
    "Sql": "",
}
_STRING_NODES = frozenset({"string_literal", "text_block"})
_ESCAPES = {"\\n": "\n", "\\t": "\t", "\\\\": "\\", '\\"': '"', "\\'": "'"}
_ESCAPE_RE = re.compile(r"\\[ntr\\\"']")
_TYPE_KINDS = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "record_declaration": "record",
    "annotation_type_declaration": "interface",
}


@lru_cache(maxsize=1)
def _parser() -> Any:
    import tree_sitter
    import tree_sitter_java

    return tree_sitter.Parser(tree_sitter.Language(tree_sitter_java.language()))


def java_callee(call: Any, source: bytes) -> tuple[str, str]:
    """(method, object) of a `method_invocation`: `jdbc.query(...)` →
    ("query", "jdbc"); `String.format(...)` → ("format", "String")."""
    name = call.child_by_field_name("name")
    obj = call.child_by_field_name("object")
    obj_name = node_text(obj, source).rsplit(".", 1)[-1] if obj is not None else ""
    return (node_text(name, source) if name is not None else ""), obj_name


def java_string_value(node: Any, source: bytes) -> tuple[str, bool]:
    """A string literal with the common escapes decoded; a text block with
    its delimiters and the first line break stripped."""
    raw = node_text(node, source)
    block = raw.startswith('"""') and raw.endswith('"""') and len(raw) >= 6
    if node.type == "text_block" or block:
        body = raw[3:-3] if block else raw
        if body.startswith("\n"):
            body = body[1:]
        return body, False
    body = raw[1:-1] if len(raw) >= 2 and raw[0] == raw[-1] == '"' else raw
    return _ESCAPE_RE.sub(lambda m: _ESCAPES.get(m.group(0), m.group(0)), body), False


JAVA_ISLANDS = IslandGrammar(
    lang=LANG_JAVA,
    call_node="method_invocation",
    string_nodes=_STRING_NODES,
    methods=JAVA_CLIENT_METHODS,
    callee=java_callee,
    string_value=java_string_value,
    format_methods=frozenset({"format", "formatted"}),
    annotations=JAVA_SQL_ANNOTATIONS,
    annotation_node="annotation",
    assign_nodes=(
        ("variable_declarator", "name", "value"),
        ("assignment_expression", "left", "right"),
    ),
    aug_assign_node=("assignment_expression", "left", "operator", "right"),
    chain_methods=frozenset({"append"}),
    chain_seed_node="object_creation_expression",
)


def _params(node: Any, source: bytes) -> str:
    p = node.child_by_field_name("parameters")
    return node_text(p, source) if p is not None else "()"


def parse_java(path: str, source: bytes) -> ParsedFile:
    """Type declarations, methods and constructors of one Java file. Its imports stay off
    `pf.includes`: their files are known only at resolution (`java_import_specs`)."""
    tree = bounded_parse.parse(_parser(), source)
    pf = ParsedFile(path=path, lang=LANG_JAVA, tree=tree, source=source)
    mod = module_scope(path)

    def add(name: str, kind: str, sig: str, node: Any, scope: list[str]) -> None:
        inner = ".".join([*scope, name])
        pf.symbols.append(
            Symbol(
                qualified_name=f"{mod}::{inner}",
                name=name,
                kind=kind,
                signature=sig,
                path=path,
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
            )
        )

    def visit(n: Any, scope: list[str]) -> None:
        t = n.type
        if t in _TYPE_KINDS:
            name = n.child_by_field_name("name")
            if name is not None:
                nm = node_text(name, source)
                add(nm, _TYPE_KINDS[t], f"{_TYPE_KINDS[t]} {nm}", n, scope)
                for c in n.children:
                    visit(c, [*scope, nm])
                return
        elif t in ("method_declaration", "constructor_declaration"):
            name = n.child_by_field_name("name")
            if name is not None:
                # `function`, the edge walker's caller kind, qualified under the class
                add(node_text(name, source), "function", _params(n, source), n, scope)
        for c in n.children:
            visit(c, scope)

    visit(tree.root_node, [])
    return pf


def _import_nodes(pf: ParsedFile) -> list[Any]:
    """The file's `import_declaration` nodes. On a tree without errors, the root's children:
    Java allows an import only at the top of a compilation unit, before its types. On one
    with an error, every node, in source order: recovery can move an import below the
    root."""
    if pf.tree is None:
        return []
    root = pf.tree.root_node
    if not root.has_error:
        return [n for n in root.children if n.type == "import_declaration"]
    out: list[Any] = []
    stack = [root]
    while stack:
        n = stack.pop()
        if n.type == "import_declaration":
            out.append(n)
        stack.extend(reversed(n.children))
    return out


def java_imports(pf: ParsedFile) -> list[str]:
    """The file's import texts, `static` dropped (`a.b.C`, `a.b.*`)."""
    out: list[str] = []
    for n in _import_nodes(pf):
        spec = node_text(n, pf.source).removeprefix("import").strip().rstrip(";").strip()
        out.append(spec.removeprefix("static").strip())
    return out


def _import_decls(pf: ParsedFile) -> list[tuple[str, bool, bool]]:
    """(dotted path, static, on demand) of each import: the `scoped_identifier` text with
    whitespace removed, whether a `static` token is present, whether an `asterisk` is. An
    import recovery left without its name is none."""
    out: list[tuple[str, bool, bool]] = []
    for n in _import_nodes(pf):
        name = next(
            (c for c in n.named_children if c.type in ("scoped_identifier", "identifier")), None
        )
        if name is None:
            continue
        kinds = {c.type for c in n.children}
        dotted = "".join(node_text(name, pf.source).split())
        out.append((dotted, "static" in kinds, "asterisk" in kinds))
    return out


def java_import_specs(pf: ParsedFile) -> list[str]:
    """The include specifiers (`jvm_imports.import_specs`) of the class each import names:
    the path of a single-type import or a static on-demand one, the path less its member
    of a static member import, and the path of a type on-demand import whose last segment
    starts upper-case (`import a.b.Outer.*;`). A package on-demand import and a platform
    import name none."""
    package = java_package(pf)
    out: dict[str, None] = {}
    for dotted, static, on_demand in _import_decls(pf):
        if static and not on_demand:
            dotted = dotted.rpartition(".")[0]
        elif on_demand and not static and not dotted.rpartition(".")[2][:1].isupper():
            continue
        if dotted and not jvm_imports.is_platform(dotted):
            out.update(dict.fromkeys(jvm_imports.import_specs(pf.path, package, dotted)))
    return list(out)


def java_import_list(pf: ParsedFile) -> list[jvm_imports.JvmImport]:
    """What F1 reads of the imports: a binding per single-type import and per static import
    of an upper-case member (a static nested type; a method or a field binds no type), and
    an on-demand record per `*` import. A platform import gets no specifiers."""
    package = java_package(pf)
    out: list[jvm_imports.JvmImport] = []
    for dotted, static, on_demand in _import_decls(pf):
        name = "" if on_demand else dotted.rpartition(".")[2]
        if static and name and not name[:1].isupper():
            continue
        specs = (
            ()
            if jvm_imports.is_platform(dotted)
            else tuple(jvm_imports.import_specs(pf.path, package, dotted))
        )
        out.append(jvm_imports.JvmImport(name, dotted, specs))
    return out


def java_file_dialect(pf: ParsedFile) -> str:
    """What the imports say the file talks to: clickhouse-java → clickhouse,
    org.postgresql → postgres, com.mysql → mysql, org.sqlite → sqlite."""
    for spec in java_imports(pf):
        low = spec.lower()
        if "clickhouse" in low:
            return "clickhouse"
        if "postgresql" in low:
            return "postgres"
        if "mysql" in low or "mariadb" in low:
            return "mysql"
        if "sqlite" in low:
            return "sqlite"
    return ""


def java_package(pf: ParsedFile) -> str:
    """The file's `package a.b.c;`, '' when absent."""
    if pf.tree is None:
        return ""
    for n in pf.tree.root_node.children:
        if n.type == "package_declaration":
            for c in n.named_children:
                if c.type in ("scoped_identifier", "identifier"):
                    return node_text(c, pf.source)
    return ""


def java_sql_units(pf: ParsedFile) -> CodeSqlUnits:
    return code_sql_units(pf, JAVA_ISLANDS, java_file_dialect(pf))


# The kinds a Java base lands on: a class or an interface; an enum or a record is final
_HERITAGE_KINDS = frozenset({"class", "interface"})
# The children of a type declaration that list its bases
_HERITAGE_LISTS = frozenset({"superclass", "super_interfaces", "extends_interfaces"})


class HeritageSite(NamedTuple):
    """One base a type lists: an `OwnedSite` (`site[:4]`), the base's written chain
    (`Map.Entry`, or the base itself), and the chain length of the innermost type enclosing
    the owner that has a base of its own, 0 for none (`_tails`)."""

    line: int
    base: str
    kind: str
    owner: int  # the index of the type in `pf.symbols`
    chain: str
    holder: int


# The nodes on the path from the root to a member or top-level type. A type under any
# other node (a block, a constructor body, a switch group, an anonymous class or enum
# constant body, an error) is local: Java gives it a scope no heritage clause outside its
# block or body reads, while `parse_java` spells it as a member (`Outer.Local`)
_MEMBER_PATH = frozenset(
    {
        "program",
        *_TYPE_KINDS,
        "class_body",
        "interface_body",
        "enum_body",
        "enum_body_declarations",
        "annotation_type_body",
    }
)


class _Walk(NamedTuple):
    """What `heritage_sites` carries down to a node: whether a node off `_MEMBER_PATH` is
    above it, the named type declarations above it, and `holder` for a type declared at it
    (-1 for no site)."""

    local: bool
    depth: int
    holder: int


# The nodes whose `class_body` child is an anonymous class: a `new` expression's and an
# enum constant's. It inherits member types and has no symbol, so no qualified name tells
# which types are declared inside it
_ANONYMOUS_HOSTS = frozenset({"object_creation_expression", "enum_constant"})


class Heritage(NamedTuple):
    """A file's heritage sites, and the (qualified name, kind) pairs only its local types
    carry."""

    sites: list[HeritageSite]
    local_types: frozenset[tuple[str, str]]


@dataclass(frozen=True)
class _ChainRule(SiteRule):
    """`inherits` for a Java base, by member chain (the text after the first `::`, a further
    `::` read as `.`). In the site's own file (`file_scope`) it lands only on a type whose
    chain is in `tails`, the part of Java's scope for the heritage clause that `_tails`
    keeps, and never on a local type (`local_types`). In another file, one F1 allows for the
    chain's first segment, it lands only at the depth the import or the package names: on
    the written chain itself in a file named after that segment (`Outer.Inner` in
    `Outer.java`), and in any other on the chain under the type the file is named after
    (`Types.Inner` in `Types.java`, the outer class an import names). Never on a type
    nested deeper, which no import opens, nor on a top-level type of a file named after
    another."""

    file_scope: str = ""
    chain: str = ""
    tails: frozenset[str] = frozenset()
    local_types: frozenset[tuple[str, str]] = frozenset()

    def lands_on(self, kind: str, qualified_name: str) -> bool:
        if not super().lands_on(kind, qualified_name):
            return False
        scope, _, rest = qualified_name.partition("::")
        tail = rest.replace("::", ".")
        if scope == self.file_scope:
            return tail in self.tails and (qualified_name, kind) not in self.local_types
        top = scope.rpartition(".")[2]
        return tail == (
            self.chain if top == self.chain.partition(".")[0] else f"{top}.{self.chain}"
        )


def _tails(chain: str, owner_chain: str, holder: int) -> frozenset[str]:
    """The member chains a base written `chain` can name in its own file: at the top level,
    or under each type that encloses the site's owner (`A.B.T` → `chain`, `A.chain`,
    `A.B.chain`), but none outside the innermost enclosing type with a base of its own,
    whose chain has `holder` segments (1 → `A.chain`, `A.B.chain`): a member type that type
    inherits may hide them. The owner's own members are not in scope in its heritage
    clause."""
    outer = owner_chain.split(".")[:-1]
    return frozenset(".".join([*outer[:k], chain]) for k in range(holder, len(outer) + 1))


def _written_chain(node: Any, source: bytes) -> list[str]:
    """The segments of a base type as written, down its first-named-child spine, so no type
    argument is read at any level: `Outer<String>.Inner` → [Outer, Inner]; [] for a node
    that is no plain type name (an annotated type, an array)."""
    rev: list[str] = []
    while node is not None:
        if node.type == "type_identifier":
            rev.append(node_text(node, source))
            return rev[::-1]
        if node.type == "scoped_type_identifier":
            last = node.named_children[-1]
            if last.type != "type_identifier":
                return []
            rev.append(node_text(last, source))
        elif node.type != "generic_type":
            return []
        node = node.named_children[0] if node.named_children else None
    return []


def _base_types(clause: Any) -> list[Any]:
    """The type nodes a `superclass`, `super_interfaces` or `extends_interfaces` child
    names."""
    out: list[Any] = []
    for c in clause.named_children:
        out.extend(c.named_children if c.type == "type_list" else [c])
    return out


def _clause_sites(clauses: list[Any], owner: int, holder: int, source: bytes) -> list[HeritageSite]:
    """The sites of one type's heritage clauses: each base written as a type name whose
    first segment starts upper-case."""
    out: list[HeritageSite] = []
    for clause in clauses:
        for b in _base_types(clause):
            chain = _written_chain(b, source)
            if chain and chain[0][:1].isupper():
                line = b.start_point[0] + 1
                out.append(
                    HeritageSite(line, chain[-1], SITE_HERITAGE, owner, ".".join(chain), holder)
                )
    return out


def heritage_sites(pf: ParsedFile) -> Heritage:
    """A `HeritageSite` for each type a class, interface, enum or record declaration
    extends or implements, in source order, and the (qualified name, kind) pairs of the
    file's local types (`_MEMBER_PATH`) that no member or top-level type also carries (two
    types of one qualified name and kind are one symbol). A base is the last segment of its
    written chain; one qualified by a lower-case segment (`org.lib.Base`) is no site, since
    no import says which file it is. A local type's base whose first segment names a local
    type of the file is no site: that local type may be the one in scope.
    `holder` is the chain length of the innermost type enclosing the owner that has a base
    of its own, 0 for none: the member types such a type inherits are in scope and unread,
    so a base binds only to a type declared inside it (`heritage_edges`). A type under an
    anonymous class or enum constant body, or under a nameless type declaration with a
    base, owns no site: no qualified name tells what is declared inside those. A type
    declaration recovery left without a name owns no site; the types nested in it still
    may."""
    if pf.tree is None:
        return Heritage([], frozenset())
    symbols = lane_symbols(pf)
    type_kinds = frozenset(_TYPE_KINDS.values())
    owner: dict[tuple[int, str], list[int]] = {}
    for i, s in enumerate(symbols):
        if s.kind in type_kinds:
            owner.setdefault((s.start_line, s.name), []).append(i)
    out: list[HeritageSite] = []
    local_owners: set[int] = set()
    local_names: set[str] = set()
    local_types: set[tuple[str, str]] = set()
    member_types: set[tuple[str, str]] = set()
    # pre-order over named nodes (a type declaration is one): the order parse_java declares in
    stack: list[tuple[Any, _Walk]] = [(pf.tree.root_node, _Walk(False, 0, 0))]
    while stack:
        n, (local, depth, holder) = stack.pop()
        t = n.type
        kids = n.named_children[::-1]
        if t not in _TYPE_KINDS:
            ctx = _Walk(local or t not in _MEMBER_PATH, depth, holder)
            if t in _ANONYMOUS_HOSTS:
                body = _Walk(ctx.local, depth, -1)
                stack.extend([(c, body if c.type == "class_body" else ctx) for c in kids])
            else:
                stack.extend([(c, ctx) for c in kids])
            continue
        name = n.child_by_field_name("name")
        clauses = [c for c in n.children if c.type in _HERITAGE_LISTS]
        inner = depth + (name is not None)
        inner_holder = holder
        if clauses and holder >= 0:
            inner_holder = inner if name is not None else -1
        ctx = _Walk(local, inner, inner_holder)
        stack.extend([(c, ctx) for c in kids])
        if name is None:
            continue
        owned = owner.get((n.start_point[0] + 1, node_text(name, pf.source)))
        if not owned:
            continue
        i = owned.pop(0)
        sym = symbols[i]
        if local:
            local_owners.add(i)
            local_names.add(sym.name)
            local_types.add((sym.qualified_name, sym.kind))
        else:
            member_types.add((sym.qualified_name, sym.kind))
        if holder >= 0:
            out += _clause_sites(clauses, i, holder, pf.source)
    sites = [
        s for s in out if s.owner not in local_owners or s.chain.split(".", 1)[0] not in local_names
    ]
    return Heritage(sites, frozenset(local_types - member_types))


def heritage_edges(
    pf: ParsedFile,
    heritage: Heritage,
    name_table: dict[str, list[tuple[str, str, str]]],
    present: Collection[str],
) -> list[Edge]:
    """The sites' `inherits` edges under F1: each base binds only to a candidate declared in
    a file the first segment of its chain can come from (`jvm_imports.TypeOrigins`; none
    when the tree has an error), and only to a type of its written chain, in its own file
    only one Java's scope gives the site and no local type (`_ChainRule`); the rest bind as
    `lane_units.bind_sites` binds a lane's. A site whose owner has an enclosing type with a
    base of its own binds only in its file, to a type declared inside the innermost such
    type: a member type that type inherits may be the one Java binds. Call after the
    file's includes are resolved."""
    origins = jvm_imports.TypeOrigins(
        pf.path,
        LANG_JAVA,
        [java_package(pf)],
        java_import_list(pf),
        pf.includes,
        present,
        has_error=pf.tree is None or pf.tree.root_node.has_error,
    )
    symbols = lane_symbols(pf)
    # by written chain, by owner, whose enclosing types are in scope, and by holder:
    # `bind_sites` keeps one rung per name and site kind in a call, and a rule applies to
    # the whole call
    groups: dict[tuple[str, str, int], list[HeritageSite]] = {}
    for s in heritage.sites:
        groups.setdefault((s.chain, symbols[s.owner].qualified_name, s.holder), []).append(s)
    edges: list[Edge] = []
    for (chain, owner, holder), group in sorted(groups.items()):
        base = group[0].base
        file_scope, _, owner_chain = owner.partition("::")
        table = (
            {}
            if holder
            else {base: origins.candidates(chain.partition(".")[0], name_table.get(base, []))}
        )
        rule = _ChainRule(
            "inherits",
            _HERITAGE_KINDS,
            file_scope=file_scope,
            chain=chain,
            tails=_tails(chain, owner_chain, holder),
            local_types=heritage.local_types,
        )
        edges += bind_sites(pf, [s[:4] for s in group], table, {SITE_HERITAGE: rule})
    return sorted(edges, key=lambda e: (e.line, e.to_qualified_name))


__all__ = [
    "JAVA_CLIENT_METHODS",
    "JAVA_ISLANDS",
    "JAVA_SQL_ANNOTATIONS",
    "LANG_JAVA",
    "Heritage",
    "HeritageSite",
    "heritage_edges",
    "heritage_sites",
    "java_callee",
    "java_file_dialect",
    "java_import_list",
    "java_import_specs",
    "java_imports",
    "java_package",
    "java_sql_units",
    "java_string_value",
    "parse_java",
]
