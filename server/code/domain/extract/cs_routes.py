"""ASP.NET Core routes as `http_route` facets: a controller's attribute routes and the
minimal APIs' `Map*` registrations.

- **Attribute routes.** A class's `[Route("…")]` templates prefix the templates of its
  methods. `[HttpGet("…")]` … `[HttpOptions]` give a method's verbs, each with its own
  template or, without one, the method's `[Route("…")]` templates or none;
  `[AcceptVerbs("GET", "HEAD", Route = "…")]` gives several; `[Route("…")]` alone is `ANY`.
  A template that starts with `/` or `~/` ignores the class's. `[controller]` is the class
  name less `Controller` and `[action]` the method name less `Async`, both lower-cased, and
  `[area]` is the parameter `{area}`. A verb with no template in a class with no route is
  routed by convention and yields none. A class with no `[Route]` of its own whose base
  class is not `Controller` or `ControllerBase` may inherit its base's, which is not read:
  only its absolute templates count, as under a class route that is not a literal. An
  abstract or generic class is no controller: ASP.NET Core serves its actions through each
  derived controller, under that controller's name, so its routes that name `[controller]`
  are skipped and its others kept. The facet sits on the attribute's line, which is inside
  the method's span: attributes are children of its declaration.
- **Minimal APIs.** `MapGet("/x", …)`, `MapPost`, `MapPut`, `MapPatch`, `MapDelete`, `Map`
  (`ANY`) and `MapMethods("/x", new[] { "PUT", "PATCH" }, …)` on the line of the call,
  under the `MapGroup("/p")` prefixes of the receiver it is called on: a chain
  (`app.MapGroup("/v1").MapGet(…)`) or a variable a chain was assigned to earlier in the
  file (`var v1 = app.MapGroup("/v1");`). A parameter typed `RouteGroupBuilder`
  (`MapTodosApi(this RouteGroupBuilder group)`) carries its caller's prefix, which is not
  read: its `Map*` calls are skipped, as a relative template under a class route that is not
  read is. Any other parameter or receiver adds no prefix.

A template, group or verb that is not a string literal is skipped. Literal segments keep
their case. A file keeps its first `lane_tree.MAX_ROUTE_FACETS` routes. Pure over the parse.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any, NamedTuple

from server.code.domain.extract.lane_tree import MAX_ROUTE_PATH, RouteFacets, arguments, route_join
from server.code.domain.extract.lang_sql_model import Facet
from server.code.domain.extract.treesitter import ParsedFile, node_text

_HTTP_VERBS: dict[str, str] = {
    "HttpGet": "GET",
    "HttpPost": "POST",
    "HttpPut": "PUT",
    "HttpPatch": "PATCH",
    "HttpDelete": "DELETE",
    "HttpHead": "HEAD",
    "HttpOptions": "OPTIONS",
}
_MAP_VERBS: dict[str, str] = {
    "MapGet": "GET",
    "MapPost": "POST",
    "MapPut": "PUT",
    "MapPatch": "PATCH",
    "MapDelete": "DELETE",
    "Map": "ANY",
}
_MAP_METHODS, _MAP_GROUP = "MapMethods", "MapGroup"
_GROUP_BUILDER = "RouteGroupBuilder"
# the framework's controller bases, which carry no `[Route]` a class could inherit
_FRAMEWORK_BASES = frozenset({"Controller", "ControllerBase"})
# the declarations whose methods are no controller's actions
_NOT_CONTROLLERS = frozenset({"struct_declaration", "interface_declaration", "record_declaration"})
_TOKEN_RE = re.compile(r"\[(controller|action|area)\]", re.I)


class _Controller(NamedTuple):
    """A class's route prefixes (None for one that is not a literal) and the value of its
    `[controller]` token, None in an abstract or generic class, where it is each derived
    controller's name."""

    prefixes: list[str | None]
    token: str | None


class _CsRoutes:
    def __init__(self, source: bytes) -> None:
        self.source = source
        self.out = RouteFacets()
        # the group prefix of each variable a `MapGroup` chain was assigned to and of each
        # parameter, None for one that is not a literal or not read
        self.groups: dict[str, str | None] = {}
        # the group prefix of each receiver chain read, by node id: a chain is read once
        self._chains: dict[int, str | None] = {}

    def run(self, root: Any) -> list[Facet]:
        stack: list[tuple[Any, _Controller | None]] = [(root, None)]
        while stack and not self.out.full:
            node, controller = stack.pop()
            t = node.type
            if t == "class_declaration":
                controller = self._controller(node)
            elif t in _NOT_CONTROLLERS:
                controller = None
            elif t == "method_declaration" and controller is not None:
                self._action(node, controller)
            elif t == "invocation_expression":
                self._map(node)
            elif t == "variable_declarator":
                self._bind(node)
            elif t == "parameter":
                self._parameter(node)
            elif t in ("comment", "using_directive"):
                continue
            stack.extend((kid, controller) for kid in reversed(node.named_children))
        return self.out.facets

    def text(self, node: Any) -> str:
        return node_text(node, self.source)

    # -- attribute routes -----------------------------------------------------------------

    def _attributes(self, node: Any) -> Iterator[tuple[str, Any, int]]:
        """(name less `Attribute`, attribute, line of its list) of each attribute on `node`."""
        for attrs in node.named_children:
            if attrs.type != "attribute_list":
                continue
            for attr in attrs.named_children:
                name = attr.child_by_field_name("name") if attr.type == "attribute" else None
                if text := _last_identifier(name, self.source):
                    yield text.removesuffix("Attribute"), attr, attrs.start_point[0] + 1

    def _attribute_arguments(self, attr: Any) -> tuple[list[Any], dict[str, Any]]:
        """An attribute's positional argument values, and its named ones by name
        (`template: "…"`, `Route = "…"`)."""
        args = next((c for c in attr.named_children if c.type == "attribute_argument_list"), None)
        return arguments(args, "attribute_argument", self.source)

    def _template(self, attr: Any) -> str | None:
        """The template an attribute names first, '' when it names none, None when it is
        not a string literal."""
        positional, named = self._attribute_arguments(attr)
        value = positional[0] if positional else named.get("template")
        return "" if value is None else self._string(value)

    def _controller(self, node: Any) -> _Controller:
        prefixes = [self._template(a) for n, a, _ in self._attributes(node) if n == "Route"]
        if not prefixes and self._app_base(node):
            prefixes = [None]  # the base's `[Route]`, which the class inherits, is not read
        if any(
            k.type == "type_parameter_list" or (k.type == "modifier" and self.text(k) == "abstract")
            for k in node.named_children
        ):
            return _Controller(prefixes, None)  # served only through its derived controllers
        name = node.child_by_field_name("name")
        token = self.text(name).removesuffix("Controller").lower() if name is not None else ""
        return _Controller(prefixes, token[:MAX_ROUTE_PATH])

    def _app_base(self, node: Any) -> bool:
        """Whether a class derives from a class other than `Controller` or `ControllerBase`:
        its base list's first entry, where C# puts the base class."""
        bases = next((c for c in node.named_children if c.type == "base_list"), None)
        base = bases.named_children[0] if bases is not None and bases.named_children else None
        return base is not None and _last_identifier(base, self.source) not in _FRAMEWORK_BASES

    def _action(self, node: Any, controller: _Controller) -> None:
        verbs: list[tuple[str, str | None, int]] = []
        routes: list[tuple[str | None, int]] = []
        for name, attr, line in self._attributes(node):
            if name in _HTTP_VERBS:
                verbs.append((_HTTP_VERBS[name], self._template(attr), line))
            elif name == "Route":
                routes.append((self._template(attr), line))
            elif name == "AcceptVerbs":
                positional, named = self._attribute_arguments(attr)
                template = self._string(named["Route"]) if "Route" in named else ""
                for verb in map(self._string, positional):
                    if verb:
                        verbs.append((verb, template, line))
        if not verbs and routes:
            verbs = [("ANY", "", routes[0][1])]
        ident = node.child_by_field_name("name")
        action = self.text(ident).removesuffix("Async").lower() if ident is not None else ""
        for verb, template, line in self.out.each(verbs):
            # a verb's own template, else the method's routes, else the class's alone
            templates = [(template, line)] if template != "" else routes or [("", line)]
            for path, at in self.out.each(templates):
                for joined in self._paths(path, controller):
                    route = self._tokens(joined, controller.token, action)
                    if route is not None:
                        self.out.add(verb, route, at, 1.0)

    def _paths(self, template: str | None, controller: _Controller) -> Iterator[str]:
        """A method template joined after each class prefix: alone when it is absolute or the
        class has none, none when it or every prefix is not a literal, or when neither names a
        route (conventional routing)."""
        if template is None:
            return
        if template.startswith(("/", "~/")):
            yield template
        elif controller.prefixes:
            for prefix in self.out.each(controller.prefixes):
                if prefix is not None:
                    yield route_join(prefix, template)
        elif template:
            yield template

    def _tokens(self, path: str, controller: str | None, action: str) -> str | None:
        """`path` with its tokens filled in, None when it names a `[controller]` whose value is
        not known."""
        if controller is None and "[controller]" in path.lower():
            return None
        fill = {"controller": controller or "", "action": action[:MAX_ROUTE_PATH], "area": "{area}"}
        return _TOKEN_RE.sub(lambda m: fill[m.group(1).lower()], path)[:MAX_ROUTE_PATH]

    # -- minimal APIs ---------------------------------------------------------------------

    def _map(self, node: Any) -> None:
        fn = node.child_by_field_name("function")
        method = _member(fn, self.source)
        if method not in _MAP_VERBS and method != _MAP_METHODS:
            return
        args = _call_arguments(node)
        path = self._string(args[0]) if args else None
        if path is None:
            return
        prefix = self._prefix(fn.child_by_field_name("expression"))
        if prefix is None:
            return
        if method in _MAP_VERBS:
            verbs = [_MAP_VERBS[method]]
        else:
            verbs = [v for v in map(self._string, _elements(args[1])) if v] if len(args) > 1 else []
        line = node.start_point[0] + 1
        for verb in self.out.each(verbs):
            self.out.add(verb, route_join(prefix, path), line, 1.0)

    def _bind(self, node: Any) -> None:
        """`var v1 = app.MapGroup("/v1")…;`: the variable stands for its value's group prefix
        in the `Map*` calls after it, '' for a value that is no group."""
        name = node.child_by_field_name("name")
        value = node.named_children[-1] if node.named_children else None
        if name is not None and value is not None and value.id != name.id:
            self.groups[self.text(name)] = self._prefix(value)

    def _parameter(self, node: Any) -> None:
        """A parameter stands for no group prefix in the `Map*` calls after it, or for one
        that is not read (None) when its type is `RouteGroupBuilder`: a group passed in
        carries the prefix its caller gave it."""
        name = node.child_by_field_name("name")
        if name is not None:
            group = _last_identifier(node.child_by_field_name("type"), self.source)
            self.groups[self.text(name)] = None if group == _GROUP_BUILDER else ""

    def _prefix(self, receiver: Any) -> str | None:
        """The `MapGroup` prefixes of a receiver chain, outermost last: '' when it holds none,
        None when one is not a literal. Each chain node is read once and kept by its id, so
        a long chain of calls costs its length, not its length squared."""
        chain: list[Any] = []
        node = receiver
        base: str | None = ""
        while node is not None:
            if node.id in self._chains:
                base = self._chains[node.id]
                break
            if node.type == "identifier":
                base = self.groups.get(self.text(node), "")
                break
            if node.type != "invocation_expression":
                break
            fn = node.child_by_field_name("function")
            if fn is None or fn.type != "member_access_expression":
                break
            chain.append(node)
            node = fn.child_by_field_name("expression")
        prefix = base
        for call in reversed(chain):
            if (
                prefix is not None
                and _member(call.child_by_field_name("function"), self.source) == _MAP_GROUP
            ):
                args = _call_arguments(call)
                segment = self._string(args[0]) if args else None
                prefix = None if segment is None else route_join(prefix, segment)
            self._chains[call.id] = prefix
        return prefix

    # -- literals -------------------------------------------------------------------------

    def _string(self, node: Any) -> str | None:
        """A string literal's value, cut at `MAX_ROUTE_PATH`: a regular one with its escapes
        read, a verbatim or raw one as written; None for any other expression."""
        t = node.type
        if t == "string_literal":
            parts = []
            for part in node.named_children:
                if part.type == "string_literal_content":
                    parts.append(self.text(part))
                elif part.type == "escape_sequence":
                    parts.append(self.text(part)[1:])  # `\\` and `\"`; a route holds no other
                else:
                    return None
            return "".join(parts)[:MAX_ROUTE_PATH]
        if t == "verbatim_string_literal":
            return self.text(node)[2:-1].replace('""', '"')[:MAX_ROUTE_PATH]
        if t == "raw_string_literal":
            content = next((c for c in node.named_children if c.type == "raw_string_content"), None)
            return self.text(content)[:MAX_ROUTE_PATH] if content is not None else ""
        return None


def _last_identifier(node: Any, source: bytes) -> str:
    """The identifier a simple or qualified name ends in (`Route`, `Mvc.Controller`), '' for
    any other node."""
    if node is not None and node.type in ("qualified_name", "alias_qualified_name"):
        node = node.child_by_field_name("name")
    return node_text(node, source) if node is not None and node.type == "identifier" else ""


def _member(fn: Any, source: bytes) -> str:
    """The member name a `receiver.Name` function names, '' for any other function."""
    if fn is None or fn.type != "member_access_expression":
        return ""
    name = fn.child_by_field_name("name")
    return node_text(name, source) if name is not None and name.type == "identifier" else ""


def _call_arguments(call: Any) -> list[Any]:
    """The argument values of an invocation, in order."""
    args = call.child_by_field_name("arguments")
    if args is None:
        return []
    return [
        a.named_children[-1]
        for a in args.named_children
        if a.type == "argument" and a.named_children
    ]


def _elements(node: Any) -> list[Any]:
    """The elements of an array or collection: `new[] { … }`, `new string[] { … }`,
    `new List<string> { … }`, `[…]`."""
    if node.type in (
        "implicit_array_creation_expression",
        "array_creation_expression",
        "object_creation_expression",
    ):
        node = next((c for c in node.named_children if c.type == "initializer_expression"), None)
    if node is None or node.type not in ("initializer_expression", "collection_expression"):
        return []
    out = []
    for element in node.named_children:
        while (
            element.type in ("collection_element", "expression_element") and element.named_children
        ):
            element = element.named_children[0]
        out.append(element)
    return out


def route_facets(pf: ParsedFile) -> list[Facet]:
    """Every route one C# file declares or maps, as `http_route` facets in file order."""
    if pf.tree is None:
        return []
    return _CsRoutes(pf.source).run(pf.tree.root_node)


__all__ = ["route_facets"]
