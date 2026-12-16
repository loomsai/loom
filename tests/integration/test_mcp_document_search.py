"""`knowledge.search` called by name over MCP, against a running server and its
ClickHouse: `loom_op` runs it with the date, folder, format and every-tag filters that
`loom_search` does not pass; a reader of one namespace gets no passage of another
through it; the default listing leaves the tool out and `all` carries it."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration._resources import letters_id, past_rate_limit_sync, unique_org

OP = "knowledge.search"
JANUARY = "2024-01-15T00:00:00Z"
MARCH = "2024-03-01T00:00:00Z"
JUNE = "2024-06-15T00:00:00Z"
# Each document's date and tags; every one holds the run's word.
DOCUMENTS: dict[str, tuple[str, list[str]]] = {
    "guides/old.md": (JANUARY, ["a", "b"]),
    "guides/new.md": (JUNE, ["a", "b"]),
    "guides/one-tag.md": (JUNE, ["a"]),
    "notes/new.md": (JUNE, ["a", "b"]),
}


@dataclass
class Tenant:
    base: str
    org: str
    ns: str
    token: str

    def post(self, op: str, body: dict[str, Any]) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.token}"}
        payload = {"org": self.org, "namespace": self.ns, **body}
        return past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=payload, headers=headers, timeout=60)
        )

    def add(self, uri: str, content: str, **fields: Any) -> None:
        r = self.post(
            "knowledge.add", {"source_uri": uri, "title": uri, "content": content, **fields}
        )
        assert r.status_code == 200, f"knowledge.add: {r.status_code} {r.text[:400]}"
        assert "ignored_args" not in r.json(), r.json()["ignored_args"]


@pytest.fixture
def tenant(control_plane_url: str, mint_test_token: Any) -> Tenant:
    org = unique_org("mcpdocs")
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="mcpdocs-writer")
    return Tenant(control_plane_url, org, f"kb-{uuid.uuid4().hex[:8]}", token)


def _mcp(t: Tenant, body: dict[str, Any], *, toolset: str = "", token: str = "") -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token or t.token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    r = past_rate_limit_sync(
        lambda: httpx.post(
            f"{t.base}/mcp" + (f"?toolset={toolset}" if toolset else ""),
            json={"jsonrpc": "2.0", "id": 1, **body},
            headers=headers,
            timeout=60,
        )
    )
    assert r.status_code == 200, r.text[:400]
    assert "error" not in r.json(), r.text[:400]
    return dict(r.json()["result"])


def _search(t: Tenant, word: str, *, token: str = "", **arguments: Any) -> dict[str, Any]:
    """The result of `loom_op` running a lexical document search for `word`, addressed to
    the tenant's namespace unless `arguments` names another."""
    sent = {
        "org": t.org,
        "namespace": t.ns,
        "query": word,
        "search_mode": "lexical",
        "top_k": 10,
        **arguments,
    }
    call = {"name": "loom_op", "arguments": {"op": OP, "arguments": sent}}
    return _mcp(t, {"method": "tools/call", "params": call}, token=token)


def _found(t: Tenant, word: str, **arguments: Any) -> set[str]:
    """The addresses a search of the tenant's namespace alone answers."""
    result = _search(t, word, namespace_scope="this", **arguments)
    assert result.get("isError") is not True, result
    answer = result["structuredContent"]
    assert "ignored_args" not in answer, answer["ignored_args"]
    return {hit["source_uri"] for hit in answer["results"]}


def test_loom_op_runs_a_document_search_inside_its_filters(tenant: Tenant) -> None:
    """Each filter `loom_search` does not pass narrows a search called by name to the
    documents it describes, alone and together. Fails when `loom_op` refuses the op or
    drops a filter on the way to it."""
    word = letters_id()
    for uri, (dated, tags) in DOCUMENTS.items():
        tenant.add(uri, f"The {word} page.\n", source_modified_at=dated, tags=tags)
    june = {"guides/new.md", "guides/one-tag.md", "notes/new.md"}
    guides = {"guides/old.md", "guides/new.md", "guides/one-tag.md"}
    both_tags = {"guides/old.md", "guides/new.md", "notes/new.md"}

    assert _found(tenant, word, since=MARCH) == june
    assert _found(tenant, word, uri_prefix=["guides/"]) == guides
    assert _found(tenant, word, tags=["a", "b"], tags_every=True) == both_tags
    # Text a caller sent has format '': no chunk is `sql`, and every one is ''.
    assert _found(tenant, word, formats=["sql"]) == set()
    assert _found(tenant, word, formats=[""]) == set(DOCUMENTS)
    together = {
        "since": MARCH,
        "uri_prefix": ["guides/"],
        "tags": ["a", "b"],
        "tags_every": True,
        "formats": [""],
    }
    assert _found(tenant, word, **together) == {"guides/new.md"}


def test_a_document_search_by_name_reads_no_other_namespace(
    tenant: Tenant, mint_test_token: Any
) -> None:
    """A reader of one namespace searches by name for a word only another namespace of
    the org holds: no hit with the op's default scope, and naming the other namespace,
    in `namespaces` or as `namespace`, is refused with none of its text or addresses.
    Fails when the op reads past the caller's namespaces over MCP."""
    word = letters_id()
    other = Tenant(tenant.base, tenant.org, f"kb-other-{uuid.uuid4().hex[:6]}", tenant.token)
    other.add("vault/key.md", f"The {word} page.\n")
    # The writer finds the word there, so an empty answer below is not an empty index.
    assert _found(other, word) == {"vault/key.md"}

    reader = mint_test_token(
        org=tenant.org, namespaces=[tenant.ns], roles=["viewer"], subject="mcpdocs-reader"
    )
    own = _search(tenant, word, token=reader)
    assert own.get("isError") is not True, own
    assert own["structuredContent"]["results"] == [], own
    for refused in (
        _search(tenant, word, token=reader, namespaces=[other.ns]),
        _search(other, word, token=reader),
    ):
        assert refused.get("isError") is True, refused
        assert word not in str(refused) and "vault/key.md" not in str(refused)


def test_the_default_listing_leaves_the_document_search_out(tenant: Tenant) -> None:
    """The default connection lists no `loom_knowledge_search`, which it reaches through
    `loom_op`; `?toolset=all` lists it. Fails when the tool joins the default listing or
    stays off `all`."""

    def names(toolset: str = "") -> set[str]:
        listed = _mcp(tenant, {"method": "tools/list", "params": {}}, toolset=toolset)
        return {tool["name"] for tool in listed["tools"]}

    default = names()
    assert "loom_knowledge_search" not in default and "loom_op" in default
    assert "loom_knowledge_search" in names("all")
