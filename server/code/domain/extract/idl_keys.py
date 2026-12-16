"""Protocol Buffers, Thrift and GraphQL definitions and references as contract facets.

Definitions (`idl_def`), at the symbol's first line, from the lane's parse:

- `proto_defs`: each message, enum, service and rpc, `proto:<package>.<Tail>` and its
  deepest `~` row (`contracts.idl_names`), and `proto:<go_package>.<Tail>` when the file
  declares a Go package;
- `thrift_defs`: each definition under each `namespace` the file declares (at most four,
  `*` first) and under the file's stem, which is the module generated code is imported
  by when no namespace names one;
- `graphql_defs`: each root field, `graphql:Query.<field>` (`Mutation`, `Subscription`,
  whatever type a `schema` block names in their place), and each object type,
  `graphql:<Type>`.

References (`idl_ref`), at each use of a generated name (at most five per name, at the
import when unused), keyed by the import's directories, every `~` level from four
components down to two:

- `py_refs`: a `_pb2` module's names, `M.Name` and `M.Outer.Inner`; a `_pb2_grpc`
  module's `<Svc>Stub(` and the stub's `<Method>(` calls; Thrift `ttypes` names and a
  service's `<Svc>.Client(` and the client's calls;
- `ts_refs`: the names imported from a `_pb`, `_connect`, `_grpc_pb` or `_grpc_web_pb`
  module, and the methods of a client `createPromiseClient(<Svc>` or
  `createClient(<Svc>` makes (first letter upper-cased);
- `go_refs`: `alias.Name` of a generated package's import, also keyed by the exact
  import path, and the methods of a client `alias.New<Svc>Client(` makes;
- `grpc_paths`: a literal gRPC path `"/pkg.Svc/Method"` in any of those languages;
- `graphql_ops`, `graphql_literals`: the root fields an operation selects, in an
  operation file and in a `gql` / `graphql` literal.

Pure: regexes over the text and the lanes' parses.
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from server.code.domain.contracts import IDL_DEF, IDL_REF, idl_names
from server.code.domain.extract import lang_graphql, lang_proto
from server.code.domain.extract.lang_sql_model import Facet
from server.code.domain.extract.package_keys import (
    TS_ASSIGNED,
    TS_ID,
    PyImports,
    TsImport,
    member_uses,
)
from server.code.domain.extract.text_lines import line_at
from server.code.domain.extract.treesitter import ParsedFile
from server.code.domain.extract.ts_workspace import package_name_of

MAX_USES = 5  # not a setting: reference rows per name and site kind

_PROTO_KINDS = frozenset(
    {lang_proto.KIND_MESSAGE, lang_proto.KIND_ENUM, lang_proto.KIND_SERVICE, lang_proto.KIND_RPC}
)
_THRIFT_NAMESPACE_RE = re.compile(r"^[^\S\n]*namespace[^\S\n]+([\w.*]+)[^\S\n]+([\w.]+)", re.M)
_MAX_THRIFT_SCOPES = 4  # not a setting: namespaces a definition's rows are keyed under
_SCHEMA_BLOCK_RE = re.compile(r"\bschema\s*(?:@\w+\s*(?:\([^()]*\)\s*)?)*\{([^{}]*)\}")
_ROOT_PAIR_RE = re.compile(r"\b(query|mutation|subscription)\s*:\s*([_A-Za-z]\w*)")
_GQL_NAME_RE = re.compile(r"[_A-Za-z]\w*")
# a type-system definition or a fragment: its selection is not an operation's
_GQL_NOT_OPERATIONS = frozenset(
    {"type", "input", "interface", "enum", "union", "scalar", "schema", "directive", "extend"}
    | {"fragment"}
)
_GQL_STOPS = frozenset({"{", *lang_graphql.ROOT_TYPES}) | _GQL_NOT_OPERATIONS
_GQL_LITERAL_RE = re.compile(r"\b(?:gql|graphql)\s*(?:\(\s*)?(`|\"\"\"|''')")
_INTERPOLATION_RE = re.compile(r"\$\{[^{}]*\}")

_GRPC_PATH_RE = re.compile(r"""['"`]/((?:[A-Za-z_]\w*\.)+)([A-Za-z_]\w*)/([A-Za-z_]\w*)['"`]""")
_TS_STUB_SUFFIXES = ("_pb", "_connect")  # also `_grpc_pb`, `_grpc_web_pb`
_TS_EXT_RE = re.compile(r"\.(?:[cm]?js|tsx?)$")
# A client bound from a generated service: group 1 the variable, group 2 the service or
# module (`_clients` keeps those the file imports)
_TS_CLIENT_RE = re.compile(rf"{TS_ASSIGNED}(?:createPromiseClient|createClient)\s*\(\s*({TS_ID})")
_PY_STUB_RE = re.compile(
    r"(?<![\w.])((?:self\.)?[A-Za-z_]\w*)\s*=\s*([A-Za-z_][\w.]*)\.([A-Za-z_]\w*)Stub\s*\("
)
_PY_THRIFT_CLIENT_RE = re.compile(
    r"(?<![\w.])((?:self\.)?[A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\.Client\s*\("
)
_GO_CLIENT_RE = re.compile(r"(?<![\w.])([\w.]+)\s*:?=\s*([A-Za-z_]\w*)\.New(\w+)Client\s*\(")
# Generated message accessors: `M.Outer.FromString` keys `Outer`, not `Outer.FromString`
_PB_ACCESSORS = frozenset({"FromString", "Name", "Value", "Values", "Keys", "Items"})
_PB_NESTED_RE = re.compile(r"\.([A-Z][a-z]\w*)")
_GO_IDL_SEGMENTS = frozenset({"gen", "genproto", "proto", "protos", "pb", "apis"})
# An API version directory (`v1`, `v2alpha1`); a bare `v2` and up is a module's major
# version suffix, which any Go module at that version carries
_GO_VERSION_RE = re.compile(r"^v(?:1|\d+(?:alpha|beta)\d*)$")
# The protobuf and gRPC runtimes: their paths look generated and name no contract
_GO_RUNTIMES = (
    "google.golang.org/protobuf/",
    "google.golang.org/grpc",
    "github.com/golang/protobuf/",
    "github.com/gogo/protobuf/",
    "github.com/cosmos/gogoproto/",
)
_GO_CLIENT_CTOR_RE = re.compile(r"^New(\w+)Client$")
_GO_SERVER_SIDE_RE = re.compile(r"^(?:Register|Unimplemented)\w+Server$")


@dataclass(frozen=True)
class _Origin:
    """Where generated names come from: the scheme and the directories they are keyed
    by, and a Go import path keyed exactly as well."""

    scheme: str
    dirs: tuple[str, ...]
    path: str = ""

    def keys(self, tail: str) -> list[tuple[str, float]]:
        names = idl_names(self.scheme, self.dirs, tail, every_suffix=True)
        if self.path:
            names.append((f"{self.scheme}:{self.path}.{tail}", 1.0))
        return names


def _rows(kind: str, names: Iterable[tuple[str, float]], line: int) -> list[Facet]:
    return [Facet(kind=kind, name=n, ordinal=0, line=line, confidence=c) for n, c in names]


def _tail(qualified_name: str) -> str:
    return qualified_name.split("::", 1)[-1]


# ---------------------------------------------------------------------- definitions


def proto_defs(pf: ParsedFile) -> list[Facet]:
    package = lang_proto.proto_package(pf).split(".")
    go_package = lang_proto.go_package(pf)
    out: list[Facet] = []
    for s in pf.symbols:
        if s.kind not in _PROTO_KINDS:
            continue
        tail = _tail(s.qualified_name)
        names = idl_names("proto", package, tail, every_suffix=False)
        if go_package:
            names.append((f"proto:{go_package}.{tail}", 1.0))
        out += _rows(IDL_DEF, names, s.start_line)
    return out


def thrift_defs(pf: ParsedFile, text: str) -> list[Facet]:
    declared = _THRIFT_NAMESPACE_RE.findall(text)
    ordered = [ns for lang, ns in declared if lang == "*"] + [
        ns for lang, ns in declared if lang != "*"
    ]
    scopes = list(dict.fromkeys(ordered))[:_MAX_THRIFT_SCOPES]
    scopes = list(dict.fromkeys([*scopes, posixpath.splitext(posixpath.basename(pf.path))[0]]))
    out: list[Facet] = []
    for s in pf.symbols:
        tail = _tail(s.qualified_name)
        names: dict[str, float] = {}
        for scope in scopes:
            names.update(idl_names("thrift", scope.split("."), tail, every_suffix=False))
        out += _rows(IDL_DEF, names.items(), s.start_line)
    return out


def graphql_defs(pf: ParsedFile, text: str) -> list[Facet]:
    roots = {t: t for t in lang_graphql.ROOT_TYPES.values()}
    for block in _SCHEMA_BLOCK_RE.finditer(text):
        pairs = _ROOT_PAIR_RE.findall(block.group(1))
        roots.update({name: lang_graphql.ROOT_TYPES[op] for op, name in pairs})
    out: list[Facet] = []
    for s in pf.symbols:
        owner, dot, field = _tail(s.qualified_name).partition(".")
        if s.kind == lang_graphql.KIND_FIELD and dot:
            name = f"graphql:{roots.get(owner, owner)}.{field}"
        elif s.signature.startswith("type ") and owner not in roots:  # a root is its fields
            name = f"graphql:{owner}"
        else:
            continue
        out.append(Facet(kind=IDL_DEF, name=name, ordinal=0, line=s.start_line, confidence=1.0))
    return out


# ---------------------------------------------------------------------- GraphQL operations


def _skip(toks: list[lang_graphql.Tok], i: int, opener: str, closer: str) -> int:
    """From the `opener` at `i`, the index past its `closer`."""
    depth = 0
    while i < len(toks):
        t = toks[i].text
        depth += (t == opener) - (t == closer)
        i += 1
        if depth == 0:
            break
    return i


def _selection(
    toks: list[lang_graphql.Tok], i: int, root: str, first_line: int, out: list[Facet]
) -> int:
    """The root fields (depth 1, an alias read through) of the selection set at `i`; the
    index past it. An inline fragment's braces are transparent: its fields are its
    parent's."""
    depth = 0
    counted: list[bool] = []  # per open brace: whether it is a field's selection set
    inline = False  # an inline fragment opens the next brace
    while i < len(toks):
        t = toks[i].text
        if t == "(":
            i = _skip(toks, i, "(", ")")
            continue
        if t == "@":  # a directive's name
            i += 2
            continue
        if t == "...":
            after = toks[i + 1].text if i + 1 < len(toks) else ""
            if after == "on":  # an inline fragment's `on Type`
                inline, i = True, i + 3
            elif after in ("@", "{"):  # an inline fragment without a type condition
                inline, i = True, i + 1
            else:  # a fragment spread's name
                i += 2
            continue
        if t == "{":
            counted.append(not inline)
            depth += not inline
            inline = False
        elif t == "}":
            depth -= counted.pop()
            if depth == 0:
                return i + 1
        elif depth == 1 and _GQL_NAME_RE.fullmatch(t):
            if i + 2 < len(toks) and toks[i + 1].text == ":":
                i += 2
                t = toks[i].text
            if not t.startswith("__"):
                line = toks[i].line + first_line - 1
                out.append(Facet(IDL_REF, f"graphql:{root}.{t}", 0, line, 1.0))
        i += 1
    return i


def graphql_ops(text: str, first_line: int = 1) -> list[Facet]:
    """The root fields each `query`, `mutation` or `subscription` (or a bare `{ … }`
    query) selects, `graphql:<Root>.<field>`, at the field."""
    toks = lang_graphql.tokens(text)
    out: list[Facet] = []
    i = 0
    while i < len(toks):
        t = toks[i].text
        if t in lang_graphql.ROOT_TYPES or t == "{":
            root = lang_graphql.ROOT_TYPES.get(t, "Query")
            while i < len(toks) and toks[i].text != "{":
                i = _skip(toks, i, "(", ")") if toks[i].text == "(" else i + 1
            i = _selection(toks, i, root, first_line, out)
        elif t in _GQL_NOT_OPERATIONS:
            i += 1
            while i < len(toks) and toks[i].text not in _GQL_STOPS:
                i = _skip(toks, i, "(", ")") if toks[i].text == "(" else i + 1
            if i < len(toks) and toks[i].text == "{":
                i = _skip(toks, i, "{", "}")
        else:
            i += 1
    return out


def graphql_literals(text: str, newlines: list[int]) -> list[Facet]:
    """`graphql_ops` over each `gql` / `graphql` template literal and triple-quoted
    `gql(…)` string, its interpolations blanked."""
    out: list[Facet] = []
    pos = 0
    while m := _GQL_LITERAL_RE.search(text, pos):
        end = text.find(m.group(1), m.end())
        if end < 0:
            break
        body = _INTERPOLATION_RE.sub(
            lambda x: " " + "\n" * x.group().count("\n"), text[m.end() : end]
        )
        out += graphql_ops(body, line_at(newlines, m.end()))
        pos = end + len(m.group(1))
    return out


# ---------------------------------------------------------------------- references


def grpc_paths(text: str, newlines: list[int]) -> list[Facet]:
    out: list[Facet] = []
    for m in _GRPC_PATH_RE.finditer(text):
        tail = f"{m.group(2)}.{m.group(3)}"
        out += _rows(
            IDL_REF,
            _Origin("proto", tuple(m.group(1)[:-1].split("."))).keys(tail),
            line_at(newlines, m.start()),
        )
    return out


def _named_refs(
    text: str, newlines: list[int], named: dict[str, tuple[_Origin, str, int]]
) -> list[Facet]:
    """Each imported name (local -> origin, generated name, import line) at its uses, at
    most `MAX_USES`, or at its import when unused."""
    if not named:
        return []
    declared = {line for _, _, line in named.values()}
    rx = re.compile(
        r"(?<![\w$.])("
        + "|".join(map(re.escape, sorted(named, key=len, reverse=True)))
        + r")(?![\w$])"
    )
    uses: dict[str, list[int]] = {local: [] for local in named}
    for m in rx.finditer(text):
        lines, line = uses[m.group(1)], line_at(newlines, m.start())
        if len(lines) < MAX_USES and line not in declared:
            lines.append(line)
    out: list[Facet] = []
    for local, (origin, name, line) in named.items():
        for at in uses[local] or [line]:
            out += _rows(IDL_REF, origin.keys(name), at)
    return out


def _member_refs(
    text: str,
    newlines: list[int],
    aliases: dict[str, tuple[_Origin, Callable[[str, int], str]]],
    *,
    calls: bool = False,
) -> list[Facet]:
    """Each `alias.member` (`alias.member(` with `calls`) the alias's tail function keys
    from the member and the offset past it (`''`: not a contract name), at most
    `MAX_USES` per alias and tail."""
    counts: Counter[tuple[str, str]] = Counter()
    out: list[Facet] = []
    for m in member_uses(text, aliases, calls=calls):
        origin, tail_of = aliases[m.group(1)]
        tail = tail_of(m.group(2), m.end(2))
        if not tail or counts[m.group(1), tail] >= MAX_USES:
            continue
        counts[m.group(1), tail] += 1
        out += _rows(IDL_REF, origin.keys(tail), line_at(newlines, m.start()))
    return out


def _clients(
    text: str,
    rx: re.Pattern[str],
    names: dict[str, _Origin],
    service: Callable[[re.Match[str]], str],
) -> dict[str, tuple[_Origin, Callable[[str, int], str]]]:
    """The client variables `rx` binds from one of `names` (group 1 the variable, group 2
    the name), each with the tail function that keys its method calls `<Svc>.<Method>`,
    `service` naming the service of a match."""
    if not names:
        return {}
    out: dict[str, tuple[_Origin, Callable[[str, int], str]]] = {}
    for m in rx.finditer(text):
        origin = names.get(m.group(2))
        if origin is None:
            continue
        # a proto rpc is called in the generated code's case, a Thrift one as declared
        out[m.group(1)] = (origin, _rpc_key(service(m), upper=origin.scheme == "proto"))
    return out


def _rpc_key(svc: str, *, upper: bool) -> Callable[[str, int], str]:
    def key(member: str, _end: int) -> str:
        return f"{svc}.{member[:1].upper() + member[1:] if upper else member}"

    return key


def _upper(member: str, _end: int) -> str:
    return member if member[:1].isupper() else ""


def ts_refs(text: str, newlines: list[int], imports: list[TsImport]) -> list[Facet]:
    named: dict[str, tuple[_Origin, str, int]] = {}
    spaces: dict[str, tuple[_Origin, Callable[[str, int], str]]] = {}
    for imp in imports:
        module = _TS_EXT_RE.sub("", imp.spec)
        if not posixpath.basename(module).endswith(_TS_STUB_SUFFIXES):
            continue
        package = package_name_of(module)
        rest = module[len(package) :] if package else module
        origin = _Origin(
            "proto",
            tuple(
                c
                for c in posixpath.dirname(rest).split("/")
                if c not in ("", ".", "..", "@", "~", "#")
            ),
        )
        named.update({local: (origin, imported, line) for imported, local, line in imp.named})
        if imp.namespace:
            spaces[imp.namespace] = (origin, _upper)
    services = {local: origin for local, (origin, _, _) in named.items()}
    clients = _clients(text, _TS_CLIENT_RE, services, lambda m: named[m.group(2)][1])
    return [
        *_named_refs(text, newlines, named),
        *_member_refs(text, newlines, spaces),
        *_member_refs(text, newlines, clients, calls=True),
        *grpc_paths(text, newlines),
    ]


def py_refs(text: str, newlines: list[int], imports: PyImports) -> list[Facet]:
    def nested(member: str, end: int) -> str:
        """`M.Outer.Inner` keys `Outer.Inner`; an accessor ends the chain."""
        if not member[:1].isupper():
            return ""
        parts = [member]
        while (m := _PB_NESTED_RE.match(text, end)) and m.group(1) not in _PB_ACCESSORS:
            parts.append(m.group(1))
            end = m.end()
        return ".".join(parts)

    def stub(member: str, _end: int) -> str:
        return member.removesuffix("Stub") if member.endswith("Stub") else ""

    named: dict[str, tuple[_Origin, str, int]] = {}
    messages: dict[str, tuple[_Origin, Callable[[str, int], str]]] = {}
    stubs: dict[str, _Origin] = {}
    services: dict[str, _Origin] = {}
    capitalised: dict[str, tuple[_Origin, str, int]] = {}
    for module, name, local, line in imports.froms:
        if name == "*":
            continue
        comps = tuple(module.lstrip(".").split("."))
        if name.endswith("_pb2"):
            messages[local] = (_Origin("proto", comps), nested)
        elif name.endswith("_pb2_grpc"):
            stubs[local] = _Origin("proto", comps)
        elif name == "ttypes":
            messages[local] = (_Origin("thrift", comps), _upper)
        elif comps[-1].endswith("_pb2"):
            named[local] = (_Origin("proto", comps[:-1]), name, line)
        elif comps[-1] == "ttypes":
            named[local] = (_Origin("thrift", comps[:-1]), name, line)
        elif name[:1].isupper():
            capitalised[local] = (_Origin("thrift", comps), name, line)
    # a capitalised name whose `.Client(` the file calls is a Thrift service module
    for m in member_uses(text, capitalised, calls=True):
        if m.group(2) == "Client":
            named[m.group(1)] = capitalised[m.group(1)]
            services[m.group(1)] = capitalised[m.group(1)][0]
    for module, local in imports.modules:
        comps = tuple(module.split("."))
        if comps[-1].endswith("_pb2"):
            messages[local] = (_Origin("proto", comps[:-1]), nested)
        elif comps[-1].endswith("_pb2_grpc"):
            stubs[local] = _Origin("proto", comps[:-1])
    clients = {
        **_clients(text, _PY_STUB_RE, stubs, lambda m: m.group(3)),
        **_clients(text, _PY_THRIFT_CLIENT_RE, services, lambda m: named[m.group(2)][1]),
    }
    return [
        *_named_refs(text, newlines, named),
        *_member_refs(text, newlines, messages),
        *_member_refs(text, newlines, {a: (o, stub) for a, o in stubs.items()}, calls=True),
        *_member_refs(text, newlines, clients, calls=True),
        *grpc_paths(text, newlines),
    ]


def _go_generated(path: str) -> bool:
    """Whether an import path names generated IDL code: a directory such as `gen` or
    `pb`, a last segment ending in `pb`, or an API version directory."""
    if path.startswith(_GO_RUNTIMES):
        return False
    segments = path.split("/")
    return (
        bool(_GO_IDL_SEGMENTS.intersection(segments))
        or segments[-1].endswith("pb")
        or any(_GO_VERSION_RE.match(s) for s in segments)
    )


def _go_member(member: str, _end: int) -> str:
    """A generated package's name: a message, enum or service; a client constructor
    keys its service, a server registration nothing."""
    if ctor := _GO_CLIENT_CTOR_RE.match(member):
        return ctor.group(1)
    return "" if _GO_SERVER_SIDE_RE.match(member) else _upper(member, _end)


def go_refs(text: str, newlines: list[int], imports: list[tuple[str, str]]) -> list[Facet]:
    origins = {
        alias: _Origin("proto", tuple(path.split("/")), path)
        for path, alias in imports
        if _go_generated(path)
    }
    clients = _clients(text, _GO_CLIENT_RE, origins, lambda m: m.group(3))
    return [
        *_member_refs(text, newlines, {a: (o, _go_member) for a, o in origins.items()}),
        *_member_refs(text, newlines, clients, calls=True),
        *grpc_paths(text, newlines),
    ]
