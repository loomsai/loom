"""Published packages and package imports as contract facets.

- `manifest_export`: a `package.json` with a `name` and no `"private": true` publishes
  `npm:<name>`, a `pyproject.toml` `[project] name` publishes `pypi:<name>` (lower case,
  `-` and `.` as `_`), a `go.mod` `module` line publishes `go:<module>`; one `pkg_export`
  row at the line that names it. A symbol's own key is composed from its path at query
  time (`contracts.package_keys`), so a rename of the package moves one row.
- `ts_imports`, `py_imports`, `go_imports`: one `pkg_import` row
  `<eco>:<package>#<Name>` per imported name at its import, or per `alias.Name` at its
  first use for a namespace or module alias. Relative imports, Node builtins, the Python
  standard library and the Go standard library are skipped.

The import scanners (`ts_import_bindings`, `py_import_bindings`, `go_import_bindings`),
`member_uses` and the TypeScript patterns `TS_ID` and `TS_ASSIGNED` are shared with
`idl_keys.py` and `http_calls.py`, which read the same imports; `contract_facets.py`
runs each scanner once per file and finds the text's newlines once for all of them.

Pure: regexes over the text.
"""

from __future__ import annotations

import json
import posixpath
import re
import sys
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass

from server.code.domain.contracts import PKG_EXPORT, PKG_IMPORT
from server.code.domain.extract.lang_sql_model import Facet
from server.code.domain.extract.text_lines import line_at
from server.code.domain.extract.ts_workspace import package_name_of

_IMPORT_CONF = 0.9

# Node's built-in modules (`module.builtinModules` without the internal ones): a
# specifier naming one is never a published package.
NODE_BUILTINS: frozenset[str] = frozenset(
    {
        "assert",
        "async_hooks",
        "buffer",
        "child_process",
        "cluster",
        "console",
        "constants",
        "crypto",
        "dgram",
        "diagnostics_channel",
        "dns",
        "domain",
        "events",
        "fs",
        "http",
        "http2",
        "https",
        "inspector",
        "module",
        "net",
        "os",
        "path",
        "perf_hooks",
        "process",
        "punycode",
        "querystring",
        "readline",
        "repl",
        "stream",
        "string_decoder",
        "sys",
        "timers",
        "tls",
        "trace_events",
        "tty",
        "url",
        "util",
        "v8",
        "vm",
        "wasi",
        "worker_threads",
        "zlib",
    }
)

TS_ID = r"[A-Za-z_$][\w$]*"
# A variable or `this.` field assigned (group 1), its type annotation bounded so that a
# line of `a: a: a: …` costs linear time
TS_ASSIGNED = rf"(?<![\w$.])((?:this\.)?{TS_ID})(?:\s*:[^=;\n]{{1,120}})?\s*=\s*(?:await\s+)?"
# One whitespace run between two tokens is matched by one quantifier, so a run of spaces
# after `import` costs linear time.
_TS_IMPORT_RE = re.compile(
    rf"\bimport\s+(?:type\s+)?(?:(?P<default>{TS_ID})"
    rf"(?:\s*,\s*(?:\{{(?P<named>[^{{}}]*)\}}|\*\s*as\s+(?P<ns>{TS_ID})))?"
    rf"|\{{(?P<only_named>[^{{}}]*)\}}|\*\s*as\s+(?P<only_ns>{TS_ID}))"
    r"""\s*from\s*['"](?P<spec>[^'"\n]+)['"]"""
    rf"|\b(?:const|let|var)\s+(?:\{{(?P<req_named>[^{{}}]*)\}}|(?P<req_ns>{TS_ID}))"
    r"""\s*=\s*require\(\s*['"](?P<req_spec>[^'"\n]+)['"]\s*\)"""
)
# `A`, `B as C`, `type D` in an import list; `A`, `B: C` in a destructured require
_TS_NAMED_RE = re.compile(rf"(?:\btype\s+)?({TS_ID})(?:\s*(?:\bas\b|:)\s*({TS_ID}))?")
# TypeScript's and Go's comments; an unclosed block comment runs to the end, so each `/*`
# does not rescan the rest
_SLASH_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?(?:\*/|\Z)", re.S)

_PY_FROM_RE = re.compile(
    r"^[^\S\n]*from[^\S\n]+([\w.]+)[^\S\n]+import[^\S\n]+(\([^()]*\)|[^\n#;]+)", re.M
)
_PY_IMPORT_RE = re.compile(r"^[^\S\n]*import[^\S\n]+([^\n#;]+)", re.M)
_PY_NAME_RE = re.compile(r"([\w.*]+)(?:\s+as\s+(\w+))?")
_PY_COMMENT_RE = re.compile(r"#[^\n]*")

# An import block holds no parenthesis once its comments are blanked, so a block stops at
# the next `(` and an unclosed `import (` on each line does not scan to the end each time
_GO_IMPORT_RE = re.compile(r'^import[^\S\n]*(?:\(([^()]*)\)|((?:[\w.]+[^\S\n]+)?"[^"\n]+"))', re.M)
_GO_SPEC_RE = re.compile(r'(?:(?<![\w.])([\w.]+)[^\S\n]+)?"([^"\n]+)"')
_GO_MAJOR_RE = re.compile(r"^v\d+$")
_NOT_GO_NAME_RE = re.compile(r"\W")

_JSON_NAME = r'"name"\s*:\s*'
_TOML_PROJECT_RE = re.compile(r"^\[project\][^\S\n]*$", re.M)
_TOML_NAME_RE = re.compile(r"^name\s*=", re.M)
_GO_MODULE_RE = re.compile(r"^module\s+\"?([^\s\"]+)", re.M)


@dataclass(frozen=True)
class TsImport:
    """One TypeScript / JavaScript import or destructured `require`."""

    spec: str
    line: int
    named: tuple[tuple[str, str, int], ...]  # (imported, local, line)
    default: str  # the default import's local name, ''
    namespace: str  # `* as ns`, ''


@dataclass(frozen=True)
class PyImports:
    """A Python file's imports: `from m import n as l` as (m, n, l, line), and
    `import m as l` as (m, l), `l` being `m` itself without an alias."""

    froms: tuple[tuple[str, str, str, int], ...]
    modules: tuple[tuple[str, str], ...]


def _blank(rx: re.Pattern[str], body: str) -> str:
    """`body` with each match of `rx` blanked, so an offset into it still holds."""
    return rx.sub(lambda m: " " * len(m.group()), body)


def ts_import_bindings(text: str, newlines: list[int]) -> list[TsImport]:
    out: list[TsImport] = []
    for m in _TS_IMPORT_RE.finditer(text):
        body_group = next(
            (g for g in ("named", "only_named", "req_named") if m.group(g) is not None), ""
        )
        body, body_at = (m.group(body_group), m.start(body_group)) if body_group else ("", 0)
        named = tuple(
            (n.group(1), n.group(2) or n.group(1), line_at(newlines, body_at + n.start()))
            for n in _TS_NAMED_RE.finditer(_blank(_SLASH_COMMENT_RE, body))
        )
        out.append(
            TsImport(
                spec=m.group("spec") or m.group("req_spec"),
                line=line_at(newlines, m.start()),
                named=named,
                default=m.group("default") or "",
                # a whole-module `require` is used as a namespace: `x.Name`
                namespace=m.group("ns") or m.group("only_ns") or m.group("req_ns") or "",
            )
        )
    return out


def py_import_bindings(text: str, newlines: list[int]) -> PyImports:
    froms: list[tuple[str, str, str, int]] = []
    for m in _PY_FROM_RE.finditer(text):
        for n in _PY_NAME_RE.finditer(_blank(_PY_COMMENT_RE, m.group(2))):
            line = line_at(newlines, m.start(2) + n.start())
            froms.append((m.group(1), n.group(1), n.group(2) or n.group(1), line))
    modules = [
        (n.group(1), n.group(2) or n.group(1))
        for m in _PY_IMPORT_RE.finditer(text)
        for n in _PY_NAME_RE.finditer(m.group(1))
    ]
    return PyImports(froms=tuple(froms), modules=tuple(modules))


def _go_names(path: str) -> list[str]:
    """The names an unaliased import is used by: the one Go tooling assumes
    (`imports.ImportPathToAssumedName`: a major-version segment names the segment
    before it, a `go-` prefix is dropped and the name ends at its first non-identifier
    character, so `pgx/v5` is `pgx` and `gopkg.in/yaml.v3` is `yaml`), and a
    major-version segment itself, which a package may be named (`k8s.io/api/core/v1`)."""
    head, _, base = path.rpartition("/")
    if head and _GO_MAJOR_RE.match(base):
        return [_go_assumed(head.rpartition("/")[2]), base]
    return [_go_assumed(base)]


def _go_assumed(segment: str) -> str:
    """`segment` without a `go-` prefix, up to its first non-identifier character."""
    return _NOT_GO_NAME_RE.split(segment.removeprefix("go-"), maxsplit=1)[0]


def go_import_bindings(text: str) -> list[tuple[str, str]]:
    """(import path, a name it is used by) of each Go import; a blank or dot import, and
    a commented-out one, is left out, since nothing names it."""
    out: list[tuple[str, str]] = []
    for m in _GO_IMPORT_RE.finditer(_blank(_SLASH_COMMENT_RE, text)):
        group = 1 if m.group(1) is not None else 2
        for s in _GO_SPEC_RE.finditer(m.group(group)):
            path = s.group(2)
            names = [s.group(1)] if s.group(1) else _go_names(path)
            out += [(path, name) for name in names if name not in ("", "_", ".")]
    return out


def member_uses(text: str, aliases: Iterable[str], *, calls: bool = False) -> list[re.Match[str]]:
    """Each `alias.member` in the text (`alias.member(` with `calls`), in source order:
    group 1 the alias, group 2 the member. An alias inside a longer dotted name is not
    one."""
    names = sorted(set(aliases), key=len, reverse=True)
    if not names:
        return []
    rx = re.compile(
        r"(?<![\w$.])("
        + "|".join(map(re.escape, names))
        + r")\s*\.\s*([A-Za-z_$][\w$]*)"
        + (r"\s*\(" if calls else "")
    )
    return list(rx.finditer(text))


def _row(name: str, line: int) -> Facet:
    return Facet(kind=PKG_IMPORT, name=name, ordinal=0, line=line, confidence=_IMPORT_CONF)


def _first_uses(
    text: str, newlines: list[int], packages: dict[str, str], *, exported_only: bool = False
) -> list[tuple[str, str, int]]:
    """(package, member, line) of each alias's first use of each member."""
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str, int]] = []
    for m in member_uses(text, packages):
        alias, member = m.group(1), m.group(2)
        if (alias, member) in seen or (exported_only and not member[:1].isupper()):
            continue
        seen.add((alias, member))
        out.append((packages[alias], member, line_at(newlines, m.start())))
    return out


def npm_package(spec: str) -> str:
    """The published package a specifier imports from, '' for a relative or alias
    specifier and for a Node builtin."""
    if spec.startswith("node:"):
        return ""
    package = package_name_of(spec)
    return "" if package in NODE_BUILTINS else package


def ts_imports(text: str, newlines: list[int], imports: list[TsImport]) -> list[Facet]:
    out: list[Facet] = []
    namespaces: dict[str, str] = {}
    for imp in imports:
        package = npm_package(imp.spec)
        if not package:
            continue
        out += [_row(f"npm:{package}#{imported}", line) for imported, _, line in imp.named]
        if imp.default:
            out.append(_row(f"npm:{package}#default", imp.line))
        if imp.namespace:
            namespaces[imp.namespace] = package
    out += [_row(f"npm:{p}#{m}", line) for p, m, line in _first_uses(text, newlines, namespaces)]
    return out


def _py_package(module: str) -> bool:
    """Whether a module can come from an installed distribution: not relative and not
    in the standard library."""
    return (
        bool(module)
        and not module.startswith(".")
        and (module.split(".", 1)[0] not in sys.stdlib_module_names)
    )


def py_imports(text: str, newlines: list[int], imports: PyImports) -> list[Facet]:
    out = [
        _row(f"pypi:{module}#{name}", line)
        for module, name, _local, line in imports.froms
        if name != "*" and _py_package(module)
    ]
    aliases = {
        local: module
        for module, local in imports.modules
        if local != module and _py_package(module)
    }
    out += [_row(f"pypi:{p}#{m}", line) for p, m, line in _first_uses(text, newlines, aliases)]
    return out


def go_imports(text: str, newlines: list[int], imports: list[tuple[str, str]]) -> list[Facet]:
    # the standard library's paths have no dot in their first segment
    aliases = {alias: path for path, alias in imports if "." in path.split("/", 1)[0]}
    return [
        _row(f"go:{p}#{m}", line)
        for p, m, line in _first_uses(text, newlines, aliases, exported_only=True)
    ]


def _line_of(text: str, rx: re.Pattern[str], start: int = 0) -> int:
    m = rx.search(text, start)
    return text.count("\n", 0, m.start()) + 1 if m else 1


def manifest_export(path: str, text: str) -> list[Facet]:
    """The package a manifest publishes, at the line that names it."""
    base = posixpath.basename(path)
    name, line = "", 1
    if base == "package.json":
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            return []
        raw = data.get("name") if isinstance(data, dict) else None
        if isinstance(raw, str) and raw and data.get("private") is not True:
            name = f"npm:{raw}"
            line = _line_of(text, re.compile(_JSON_NAME + re.escape(json.dumps(raw))))
    elif base == "pyproject.toml":
        try:
            project = tomllib.loads(text).get("project")
        except tomllib.TOMLDecodeError:
            return []
        raw = project.get("name") if isinstance(project, dict) else None
        if isinstance(raw, str) and raw:
            name = "pypi:" + re.sub(r"[-.]", "_", raw.lower())
            section = _TOML_PROJECT_RE.search(text)
            line = _line_of(text, _TOML_NAME_RE, section.end() if section else 0)
    elif base == "go.mod" and (m := _GO_MODULE_RE.search(text)):
        name, line = f"go:{m.group(1)}", _line_of(text, _GO_MODULE_RE)
    return [Facet(kind=PKG_EXPORT, name=name, ordinal=0, line=line, confidence=1.0)] if name else []
