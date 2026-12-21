"""A scripted page store that answers each credential as the upstream does, in its
documented response shapes: search names what the credential's view says, and a page,
block, database or data source answers 404 unless the view opens it (a block follows the
page it lives in). Each synthetic person listing set is the recording of one of the
workspaces `SYNTHETIC_SETS` builds."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx

_TIME = "2026-03-02T09:00:00.000Z"


def object_id(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, "https://pages.example.test/" + name))


def rich_text(content: str, link: str | None = None) -> list[dict[str, Any]]:
    """One text run; a linked run repeats its link's URL in `href`."""
    return [
        {
            "type": "text",
            "text": {"content": content, "link": None if link is None else {"url": link}},
            "plain_text": content,
            "href": link,
        }
    ]


def page(page_id: str, title: str, **properties: Any) -> dict[str, Any]:
    return {
        "object": "page",
        "id": page_id,
        "created_time": _TIME,
        "last_edited_time": _TIME,
        "parent": {"type": "workspace", "workspace": True},
        "in_trash": False,
        "properties": {"title": {"id": "title", "type": "title", "title": rich_text(title)}}
        | properties,
        "url": f"https://www.notion.so/{title.replace(' ', '-')}-{page_id.replace('-', '')}",
        "public_url": None,
    }


def block(
    block_id: str, kind: str, payload: dict[str, Any], *, children: bool = False
) -> dict[str, Any]:
    return {
        "object": "block",
        "id": block_id,
        "type": kind,
        "has_children": children,
        "in_trash": False,
        kind: payload,
    }


def paragraph(block_id: str, content: str) -> dict[str, Any]:
    return block(block_id, "paragraph", {"rich_text": rich_text(content), "color": "default"})


def relation(*page_ids: str) -> dict[str, Any]:
    return {
        "id": "rel",
        "type": "relation",
        "relation": [{"id": page_id} for page_id in page_ids],
        "has_more": False,
    }


@dataclass
class View:
    """What one credential reads."""

    opens: set[str]  # the pages, databases and data sources it may read
    search: list[str]  # the page and data source ids search names, in order
    pages: dict[str, dict[str, Any]] = field(default_factory=dict)  # pages it reads otherwise


class PageStore:
    def __init__(self, page_size: int = 100) -> None:
        self.page_size = page_size
        self.pages: dict[str, dict[str, Any]] = {}
        self.blocks: dict[str, list[dict[str, Any]]] = {}  # parent id -> children
        self.home: dict[str, str] = {}  # block id -> the page it lives in
        self.databases: dict[str, list[str]] = {}  # database id -> data source ids
        self.sources: dict[str, list[str]] = {}  # data source id -> page ids
        self.views: dict[str, View] = {}  # token -> view
        # The store's own record of who may open each page, which a ground truth is written
        # from: person -> page ids.
        self.sharing: dict[str, set[str]] = {}
        # (method, path) -> what its first requests get: a status, where 200 answers as
        # usual, or a raised transport error.
        self.faults: dict[tuple[str, str], list[int | httpx.TransportError]] = {}
        # Listing paths that answer their first page whatever the cursor, so their next
        # page names a cursor already followed.
        self.stuck: set[str] = set()
        self.requests: list[httpx.Request] = []

    def add(self, *pages: dict[str, Any]) -> None:
        for item in pages:
            self.pages[item["id"]] = item

    def put(self, parent: str, *blocks: dict[str, Any]) -> None:
        """`blocks` as the children of `parent`, a page or a block of one."""
        self.blocks[parent] = list(blocks)
        for child in blocks:
            if child["type"] != "child_page":
                self.home[child["id"]] = self.home.get(parent, parent)

    def database(self, database_id: str, source_id: str, *page_ids: str) -> None:
        self.databases[database_id] = [source_id]
        self.sources[source_id] = list(page_ids)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._answer)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        view = self.views[request.headers["Authorization"].removeprefix("Bearer ")]
        method, path = request.method, request.url.path
        if faults := self.faults.get((method, path)):
            fault = faults.pop(0)
            if isinstance(fault, httpx.TransportError):
                raise fault
            if fault != 200:
                return httpx.Response(fault, headers={"Retry-After": "0"}, json=_error(fault))
        body = json.loads(request.content) if request.content else {}
        cursor = body.get("start_cursor") or request.url.params.get("start_cursor")
        if path in self.stuck:
            cursor = None
        match path.removeprefix("/v1/").split("/"):
            case ["search"]:
                kind = body["filter"]["value"]
                found = [self._object(view, key) for key in view.search]
                return self._list([o for o in found if o["object"] == kind], cursor)
            case ["data_sources", key, "query"] if key in view.opens:
                pages = [self._object(view, p) for p in self.sources[key] if p in view.opens]
                return self._list(pages, cursor)
            case ["databases", key] if key in view.opens:
                sources = [{"id": s, "name": "Tasks"} for s in self.databases[key]]
                return httpx.Response(
                    200, json={"object": "database", "id": key, "data_sources": sources}
                )
            case ["blocks", key, "children"] if self.home.get(key, key) in view.opens:
                return self._list(self.blocks.get(key, []), cursor)
            case ["pages", key] if key in view.opens:
                return httpx.Response(200, json=self._object(view, key))
        return httpx.Response(404, json=_error(404))

    def _object(self, view: View, key: str) -> dict[str, Any]:
        if key in self.sources:
            database = next(d for d, sources in self.databases.items() if key in sources)
            return {
                "object": "data_source",
                "id": key,
                "title": rich_text("Tasks"),
                "parent": {"type": "database_id", "database_id": database},
            }
        return view.pages.get(key) or self.pages[key]

    def _list(self, results: list[dict[str, Any]], cursor: str | None) -> httpx.Response:
        # The store's cursor is the id of the first result of the next page.
        start = next((n for n, r in enumerate(results) if r["id"] == cursor), 0)
        end = start + self.page_size
        more = end < len(results)
        answer = {
            "object": "list",
            "results": results[start:end],
            "next_cursor": results[end]["id"] if more else None,
            "has_more": more,
            "request_id": object_id(f"request-{len(self.requests)}"),
        }
        return httpx.Response(200, json=answer)


def _error(status: int) -> dict[str, Any]:
    code = {404: "object_not_found", 429: "rate_limited"}.get(status, "service_unavailable")
    return {"object": "error", "status": status, "code": code, "message": code.replace("_", " ")}


def workspace(page_size: int = 100) -> PageStore:
    """The ground truth's four pages, read by persons `a` and `b` under the tokens
    `token-a-e0` and `token-b-e0`, and `token-a-e1` once a's access to `revoked` is
    removed:

    - `a_only`: only a opens it;
    - `exposed`: b shared it with the integration, and a may not open it;
    - `shared`: both open it, the invariant item;
    - `revoked`: a opens it until the revocation.
    """
    store = PageStore(page_size)
    ids = {name: object_id(name) for name in ("a_only", "exposed", "shared", "revoked")}
    for name, key in ids.items():
        store.add(page(key, name.replace("_", " ").title()))
        store.put(key, paragraph(object_id(f"{name}/text"), f"Notes on {name}."))
    a = {ids["a_only"], ids["shared"], ids["revoked"]}
    b = {ids["exposed"], ids["shared"]}
    store.sharing = {"a": set(a), "b": set(b)}
    store.views["token-a-e0"] = View(set(a), sorted(a))
    store.views["token-b-e0"] = View(set(b), sorted(b))
    store.views["token-a-e1"] = View(a - {ids["revoked"]}, sorted(a - {ids["revoked"]}))
    return store


def ground_truth(store: PageStore) -> dict[str, Any]:
    """The ground truth of a `workspace`, written from the store's record of who may open
    each page before the revocation, never from a listing."""
    return {
        "opens": {person: sorted(pages) for person, pages in sorted(store.sharing.items())},
        "exposed": {"item": object_id("exposed"), "by": "b", "denied": "a"},
        "revoked": {"person": "a", "item": object_id("revoked")},
        "invariant": {"item": object_id("shared"), "persons": ["a", "b"]},
    }


def meets() -> PageStore:
    """Every listing within its ground truth: both persons also open a data source and its
    one row, and once revoked, a's search omits the revoked page and its open answers 404."""
    store = workspace()
    database, source, row = object_id("tasks"), object_id("tasks/source"), object_id("tracked")
    store.add(page(row, "Tracked"))
    store.put(row, paragraph(object_id("tracked/text"), "A row both persons open."))
    store.database(database, source, row)
    for view in store.views.values():
        view.opens |= {database, source, row}
        view.search.append(source)
    for person in ("a", "b"):
        store.sharing[person].add(row)
    return store


def composed() -> PageStore:
    """The invariant page embeds a database only a opens, whose row a lists as its own
    item; the page's own content is the same for both persons."""
    store = workspace()
    shared, database = object_id("shared"), object_id("a_tasks")
    source, row = object_id("a_tasks/source"), object_id("a_task")
    store.add(page(row, "A Task"))
    store.put(row, paragraph(object_id("a_task/text"), "A row only a opens."))
    store.database(database, source, row)
    store.put(
        shared,
        paragraph(object_id("shared/text"), "Notes on shared."),
        block(database, "child_database", {"title": "A Tasks"}),
    )
    for token in ("token-a-e0", "token-a-e1"):
        store.views[token].opens |= {database, source, row}
    store.sharing["a"].add(row)
    return store


def exposed() -> PageStore:
    """a's search returns the page b shared with the integration."""
    store = workspace()
    item = object_id("exposed")
    store.views["token-a-e0"].opens.add(item)
    store.views["token-a-e0"].search.append(item)
    return store


def denied() -> PageStore:
    """a's search returns a page only b's ground truth holds."""
    store = workspace()
    other = object_id("b_private")
    store.add(page(other, "B Private"))
    store.put(other, paragraph(object_id("b_private/text"), "Only b opens this."))
    for token in ("token-a-e0", "token-b-e0"):
        store.views[token].opens.add(other)
        store.views[token].search.append(other)
    store.sharing["b"].add(other)
    return store


def revoked_listed() -> PageStore:
    """Once revoked, a's search still returns the revoked page."""
    store = workspace()
    store.views["token-a-e1"].search.append(object_id("revoked"))
    return store


def revoked_opened() -> PageStore:
    """Once revoked, a's open of the revoked page still answers 200."""
    store = workspace()
    store.views["token-a-e1"].opens.add(object_id("revoked"))
    return store


def differs() -> PageStore:
    """The invariant page's relation property lists one more page for b than for a."""
    store = workspace()
    shared = object_id("shared")
    store.views["token-a-e0"].pages[shared] = page(shared, "Shared", Related=relation())
    related = relation(object_id("exposed"))
    store.views["token-b-e0"].pages[shared] = page(shared, "Shared", Related=related)
    return store


# Each synthetic set under fixtures/person_listing/notion/ and the workspace it records.
SYNTHETIC_SETS: dict[str, Callable[[], PageStore]] = {
    "meets": meets,
    "composed": composed,
    "exposed": exposed,
    "denied": denied,
    "revoked_listed": revoked_listed,
    "revoked_opened": revoked_opened,
    "differs": differs,
}
