"""Laravel and Symfony routes as `http_route` facets.

- **Laravel.** `Route::get('/x', …)`, `post`, `put`, `patch`, `delete`, `options`, `any`
  (`ANY`), `view` (`GET`) and `match(['get', 'post'], '/x', …)`, on the line of the call;
  the same calls on `$router`, `$app`, `$route`, `$routes` or `$group` (Lumen), or on a
  chain that starts at one (`Route::middleware('auth')->get(…)`). `resource('photos', …)`
  is the eight routes of a resource controller (its update as both `PUT` and `PATCH`) and
  `apiResource` the six without `create` and `edit`, at 0.9: the controller may serve
  fewer. A `group` call's closure reads under the `prefix('…')` calls of its chain and the
  `'prefix' => '…'` of its array argument, or under its first argument when that is a
  string (`$routes->group('admin', …)`, `$app->group('/api', …)`), and `routes/api.php`
  under `/api`, Laravel's default.
- **Symfony.** A class's `#[Route('/p')]` attributes prefix the `#[Route('/x', methods:
  ['GET'])]` attributes of its methods (`path:` names the path too, and no `methods` is
  `ANY`), each on the attribute's line. A `@Route("/x", methods={"GET"})` annotation in the
  doc comment above a method is read the same way at 0.9, on the method's first line, which
  is inside its span as an attribute's line is; one above a class gives its prefixes when it
  has no attribute. An invokable controller, a class with `__invoke` and no routed method,
  serves its class's routes, recorded on `__invoke`'s first line. An abstract class serves
  none: Symfony's loader skips it, and each concrete child serves the methods it inherits
  under its own class prefix, which is not read.

A path, prefix or verb that is not a string literal is skipped, and a group whose prefix is
not one hides the routes inside it. A file keeps its first `lane_tree.MAX_ROUTE_FACETS`
routes. Pure over the parse.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from server.code.domain.extract.lane_tree import MAX_ROUTE_PATH, RouteFacets, arguments, route_join
from server.code.domain.extract.lang_php import last_name, literal
from server.code.domain.extract.lang_sql_model import Facet
from server.code.domain.extract.treesitter import ParsedFile, node_text

_VERBS: dict[str, str] = {
    "get": "GET",
    "post": "POST",
    "put": "PUT",
    "patch": "PATCH",
    "delete": "DELETE",
    "options": "OPTIONS",
    "any": "ANY",
    "view": "GET",
}
# the routes of a resource controller, after its base path
_RESOURCE: tuple[tuple[str, str], ...] = (
    ("GET", ""),
    ("GET", "/create"),
    ("POST", ""),
    ("GET", "/{id}"),
    ("GET", "/{id}/edit"),
    ("PUT", "/{id}"),
    ("PATCH", "/{id}"),
    ("DELETE", "/{id}"),
)
_API_RESOURCE = tuple(r for r in _RESOURCE if not r[1].endswith(("/create", "/edit")))
_ROUTE_CALLS = frozenset({*_VERBS, "match", "resource", "apiResource", "group"})
_RECEIVERS = frozenset({"$router", "$app", "$route", "$routes", "$group"})
_CALLS = frozenset({"scoped_call_expression", "member_call_expression"})
_API_ROUTES_RE = re.compile(r"(?:^|/)routes/api\.php$")
# An annotation's arguments stop at its `)` and no later than the next annotation: an
# unclosed one is not read on to the end of the comment from each.
_ANNOTATION_RE = re.compile(r"@Route\(((?:(?!@Route\()[^)])*)\)")
# an annotation argument's key (`methods=`) or a quoted string
_ANNOTATION_ARG_RE = re.compile(r'\b(\w+)\s*=|"([^"\n]*)"')

# (whether a call is made on Laravel's router, the prefix its chain's `prefix('…')` calls
# give it, None when one is not a literal)
_Chain = tuple[bool, str | None]
# a Symfony route: (path, None when it is not a literal; methods; line; confidence)
_Route = tuple[str | None, list[str], int, float]
# a Symfony class route: (path, None when it is not a literal; methods; confidence)
_ClassRoute = tuple[str | None, list[str], float]


class _PhpRoutes:
    def __init__(self, source: bytes) -> None:
        self.source = source
        self.out = RouteFacets()
        # the router value of each call of a chain read, by node id: a chain is read once
        self._chains: dict[int, _Chain] = {}

    def run(self, root: Any, prefix: str | None) -> list[Facet]:
        # (node, the group prefix it reads under, the comment right before it)
        stack: list[tuple[Any, str | None, Any]] = [(root, prefix, None)]
        while stack and not self.out.full:
            node, prefix, doc = stack.pop()
            t = node.type
            if t in ("comment", "text"):
                continue
            inner = prefix
            if t == "class_declaration":
                self._record_class(node, doc)
            elif t in _CALLS:
                inner = self._laravel(node, prefix)
            args = node.child_by_field_name("arguments") if inner != prefix else None
            kids = node.named_children
            stack.extend(
                (
                    kids[i],
                    inner if args is not None and kids[i].id == args.id else prefix,
                    _doc_before(kids, i),
                )
                for i in range(len(kids) - 1, -1, -1)
            )
        return self.out.facets

    def text(self, node: Any) -> str:
        return node_text(node, self.source)

    def _name(self, node: Any) -> str:
        """The name a call or declaration names, '' for none (`$object->$method()`)."""
        name = node.child_by_field_name("name")
        return self.text(name) if name is not None and name.type == "name" else ""

    def _arguments(self, args: Any) -> tuple[list[Any], dict[str, Any]]:
        """The positional argument values of a call or attribute, in order, and the named
        ones by name (`methods: […]`)."""
        return arguments(args, "argument", self.source)

    def _value(self, node: Any) -> str | None:
        """A string literal's text cut at `MAX_ROUTE_PATH`, '' for an empty one; None for
        any other expression or a string with an interpolation or an escape."""
        if node is None or node.type not in ("string", "encapsed_string"):
            return None
        if not node.named_children:
            return ""
        return literal(node, self.source)[:MAX_ROUTE_PATH] or None

    def _strings(self, node: Any) -> list[str]:
        """The literal strings of an array (`['GET', 'POST']`) or the one string given."""
        if node is not None and node.type == "array_creation_expression":
            values = (e.named_children[-1] for e in node.named_children if e.named_children)
            return [v for v in map(self._value, values) if v]
        value = self._value(node)
        return [value] if value else []

    # -- Laravel --------------------------------------------------------------------------

    def _laravel(self, node: Any, prefix: str | None) -> str | None:
        """Record the routes a router call registers under `prefix`, and return the prefix
        its arguments read under: a `group`'s own, else `prefix`."""
        call = self._name(node)
        if call not in _ROUTE_CALLS:
            return prefix
        routed, chained = self._router(node)
        if not routed:
            return prefix
        under = None if prefix is None or chained is None else route_join(prefix, chained)
        positional, _ = self._arguments(node.child_by_field_name("arguments"))
        if call == "group":
            own = self._group_prefix(positional[0]) if positional else ""
            return None if under is None or own is None else route_join(under, own)
        if under is None:
            return prefix
        line = node.start_point[0] + 1
        if call in ("resource", "apiResource"):
            base = self._value(positional[0]) if positional else None
            if base is not None:
                base = route_join(under, base.replace(".", "/{id}/"))  # `photos.comments`
                for verb, tail in self.out.each(_RESOURCE if call == "resource" else _API_RESOURCE):
                    self.out.add(verb, base + tail, line, 0.9)
            return prefix
        if call == "match":
            verbs = self._strings(positional[0]) if positional else []
            path = self._value(positional[1]) if len(positional) > 1 else None
        else:
            verbs = [_VERBS[call]]
            path = self._value(positional[0]) if positional else None
        if path is not None:
            for verb in self.out.each(verbs):
                self.out.add(verb, route_join(under, path), line, 1.0)
        return prefix

    def _router(self, call: Any) -> _Chain:
        """Whether `call` is made on Laravel's router (`Route::`, `$router` and the other
        receivers, or a chain of calls that starts at one) and the prefix of the chain's
        `prefix('…')` calls. Each call of a chain is read once and kept by its id, so a long
        chain costs its length, not its length squared."""
        links: list[Any] = []
        node = call
        while True:
            if node.type == "scoped_call_expression":
                scope = last_name(node.child_by_field_name("scope"))
                value: _Chain = (scope is not None and self.text(scope) == "Route", "")
                break
            obj = node.child_by_field_name("object")
            if obj is None or obj.type not in _CALLS:
                receiver = obj is not None and obj.type == "variable_name"
                value = (receiver and self.text(obj) in _RECEIVERS, "")
                break
            if obj.id in self._chains:
                value = self._chains[obj.id]
                break
            links.append(obj)
            node = obj
        for link in reversed(links):
            routed, prefix = value
            if routed and prefix is not None and self._name(link) == "prefix":
                positional, _ = self._arguments(link.child_by_field_name("arguments"))
                segment = self._value(positional[0]) if positional else None
                prefix = None if segment is None else route_join(prefix, segment)
            value = self._chains[link.id] = (routed, prefix)
        return value

    def _group_prefix(self, node: Any) -> str | None:
        """A group's own prefix: its first argument when that is a string (`$routes->group(
        'admin', …)`, `$app->group('/api', …)`), else the `'prefix' => '…'` of its array
        argument; '' when it has none, None when it is not a literal."""
        if node.type in ("string", "encapsed_string"):
            return self._value(node)
        if node.type != "array_creation_expression":
            return ""
        for element in node.named_children:
            pair = element.named_children
            if len(pair) == 2 and self._value(pair[0]) == "prefix":
                return self._value(pair[1])
        return ""

    # -- Symfony --------------------------------------------------------------------------

    def _route_attributes(self, node: Any) -> Iterator[Any]:
        """The `#[Route(…)]` attributes on a declaration."""
        attrs = node.child_by_field_name("attributes")
        for group in attrs.named_children if attrs is not None else ():
            for attr in group.named_children:
                name = last_name(attr.named_children[0]) if attr.named_children else None
                if attr.type == "attribute" and name is not None and self.text(name) == "Route":
                    yield attr

    def _attribute_route(self, attr: Any) -> tuple[str | None, list[str]]:
        """An attribute's path ('' when it names none, None when it is not a literal) and
        its methods (`ANY` when it names none)."""
        positional, named = self._arguments(attr.child_by_field_name("parameters"))
        path = positional[0] if positional else named.get("path")
        methods = named.get("methods")
        verbs = self._strings(methods) if methods is not None else ["ANY"]
        return ("" if path is None else self._value(path)), verbs

    def _annotations(self, doc: Any) -> Iterator[tuple[str, list[str]]]:
        """(path, methods) of each `@Route(…)` annotation in a doc comment: the first quoted
        string or `path=`, and `methods=` (`ANY` when it names none)."""
        text = self.text(doc) if doc is not None else ""
        if not text.startswith("/**"):
            return
        for m in _ANNOTATION_RE.finditer(text):
            path: str | None = None
            methods: list[str] = []
            key = ""
            for word, string in _ANNOTATION_ARG_RE.findall(m.group(1)):
                if word:
                    key = word
                elif key in ("", "path") and path is None:
                    path = string[:MAX_ROUTE_PATH]
                elif key == "methods" and string:
                    methods.append(string)
            if path is not None:
                yield path, methods or ["ANY"]

    def _record_class(self, node: Any, doc: Any) -> None:
        """Record a class's Symfony routes: each method's under the class's prefixes, and for
        an invokable controller (`__invoke` and no routed method) the class's own, on
        `__invoke`'s first line, as Symfony's loader reads it. An abstract class has none."""
        if any(k.type == "abstract_modifier" for k in node.named_children):
            return
        routes = self._class_routes(node, doc)
        prefixes = [path for path, _, _ in routes]
        body = node.child_by_field_name("body")
        kids = body.named_children if body is not None else []
        invoke, routed = None, False
        for i, kid in enumerate(kids):
            if kid.type != "method_declaration":
                continue
            own = self._method_routes(kid, _doc_before(kids, i))
            self._record(own, prefixes)
            routed = routed or bool(own)
            if self._name(kid) == "__invoke":
                invoke = kid
        if routes and invoke is not None and not routed:
            line = invoke.start_point[0] + 1
            self._record([(path, verbs, line, conf) for path, verbs, conf in routes], [])

    def _class_routes(self, node: Any, doc: Any) -> list[_ClassRoute]:
        """A class's routes: its attributes' at 1.0, or else its annotations' at 0.9."""
        routes = [(*self._attribute_route(a), 1.0) for a in self._route_attributes(node)]
        return routes or [(path, verbs, 0.9) for path, verbs in self._annotations(doc)]

    def _method_routes(self, node: Any, doc: Any) -> list[_Route]:
        """A method's routes: its attributes' at 1.0 on their lines, then its annotations'
        at 0.9 on its first line."""
        routes: list[_Route] = []
        for attr in self._route_attributes(node):
            path, verbs = self._attribute_route(attr)
            routes.append((path, verbs, attr.start_point[0] + 1, 1.0))
        first = node.start_point[0] + 1
        routes += [(path, verbs, first, 0.9) for path, verbs in self._annotations(doc)]
        return routes

    def _record(self, routes: list[_Route], prefixes: list[str | None]) -> None:
        """Each route with a literal path under each literal prefix, or alone with none."""
        for path, verbs, line, confidence in self.out.each(routes):
            if path is None:
                continue
            for prefix in self.out.each(prefixes or [""]):
                if prefix is not None:
                    for verb in self.out.each(verbs):
                        self.out.add(verb, route_join(prefix, path), line, confidence)


def _doc_before(kids: list[Any], i: int) -> Any:
    """The comment right before the `i`th of `kids`, None when there is none."""
    return kids[i - 1] if i and kids[i - 1].type == "comment" else None


def route_facets(pf: ParsedFile) -> list[Facet]:
    """Every route one PHP file registers or declares, as `http_route` facets in file
    order."""
    if pf.tree is None:
        return []
    prefix = "/api" if _API_ROUTES_RE.search(pf.path) else ""
    return _PhpRoutes(pf.source).run(pf.tree.root_node, prefix)


__all__ = ["route_facets"]
