"""memory.instructions_sync and memory.instructions_plan against a running server: a sync
records which memories a repository's instruction files carry, memory.get shows the refs, a
session in the repository no longer receives a memory its instruction file carries, a
marker the caller cannot reach answers as a random one does, an erasure deletes the refs,
and a plan adds a rule a person stated, marks a line in its words and lists a reworded one.

Skips without LOOM_BASE_URL (tests/integration/conftest.py); the residue checks also need
LOOM_CH_HOST. The marker of a same-org namespace the token cannot read is checked only on
a server that enforces auth.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

AGENT = "it"


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def _ok(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _post(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _auth_enforced(base: str) -> bool:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post("/v1/memory.instructions_sync", json={}).status_code == 401


class _Repo:
    """One org's memories tagged with one repository, and syncs at ever later commits."""

    def __init__(self, base: str, mint: Any, org: str, repo_id: str) -> None:
        self.base, self.org, self.tag = base, org, f"repo:{repo_id}"
        self.admin = mint(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
        self._at = int(time.time()) - 10_000

    def remember(
        self, namespace: str, key: str, user_id: str = "-", **fields: Any
    ) -> dict[str, Any]:
        body = {
            "org": self.org,
            "namespace": namespace,
            "agent": AGENT,
            "user_id": user_id,
            "memory_key": key,
            "value": f"Run the formatter before each commit ({key}).",
            "tags": [self.tag],
            **fields,
        }
        return _ok(self.base, self.admin, "memory.set", body)

    def sync(
        self,
        token: str,
        namespaces: list[str],
        markers: list[str],
        loaded_by: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """One sync at a commit later than the last; every marker in AGENTS.md, loaded by
        the clients `loaded_by` names."""
        self._at += 1
        body = {
            "org": self.org,
            "repo": self.tag,
            "repo_name": "acme/widgets",
            "commit": uuid.uuid4().hex + uuid.uuid4().hex[:8],
            "committed_at": self._at,
            "namespaces": namespaces,
            "markers": [
                {"marker": m, "path": "AGENTS.md", "loaded_by": list(loaded_by)} for m in markers
            ],
        }
        return _ok(self.base, token, "memory.instructions_sync", body)

    def sync_until_present(
        self,
        token: str,
        namespaces: list[str],
        markers: list[str],
        loaded_by: tuple[str, ...] = (),
    ) -> None:
        """Sync until every marker is present: under the Postgres memory authority the
        lookup reads ClickHouse's copy of the memory, which can lag a write by seconds."""
        for _ in range(30):
            if self.sync(token, namespaces, markers, loaded_by)["present"] == len(markers):
                return
            time.sleep(1)
        pytest.fail("the markers never resolved")


def _marker(written: dict[str, Any]) -> str:
    return f"loom:{written['memory_id'].replace('-', '')[:12]}.{written['content_sha256'][:8]}"


def _refs(ch: Any, org: str) -> set[tuple[str, str, str]]:
    """`(namespace, user_id, state)` of every ref row the table holds for the org, old
    versions included."""
    rows = ch.query(
        "SELECT DISTINCT namespace, user_id, toString(state) FROM loom.memory_instruction_refs "
        "WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    return {(str(r[0]), str(r[1]), str(r[2])) for r in rows}


def test_sync_records_refs_and_memory_get_shows_them(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org, ns = unique_org("instructions"), f"app-{uuid.uuid4().hex[:6]}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    written = repo.remember(ns, "conventions/format")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    repo.sync_until_present(writer, [ns], [_marker(written)])

    got = _ok(
        control_plane_url,
        repo.admin,
        "memory.get",
        {"org": org, "namespace": ns, "agent": AGENT, "memory_key": "conventions/format"},
    )
    [ref] = got["instruction_refs"]
    assert (ref["repo"], ref["repo_name"], ref["path"]) == (repo.tag, "acme/widgets", "AGENTS.md")
    assert (ref["state"], ref["current"]) == ("present", True)
    by_id = _ok(
        control_plane_url,
        repo.admin,
        "memory.get_by_id",
        {"org": org, "memory_id": written["memory_id"]},
    )
    assert by_id["instruction_refs"] == got["instruction_refs"]

    # The line gone from a later commit: the ref is declined, and the memory reads so.
    assert repo.sync(writer, [ns], [])["declined"] == 1
    got = _ok(
        control_plane_url,
        repo.admin,
        "memory.get",
        {"org": org, "namespace": ns, "agent": AGENT, "memory_key": "conventions/format"},
    )
    assert [r["state"] for r in got["instruction_refs"]] == ["declined"]


def test_sync_hides_with_header_only(control_plane_url: str, mint_test_token: Any) -> None:
    """After a sync, a memory whose line a file loaded by Claude Code carries is left out of
    memory.search, search.query over HTTP and loom_search over MCP, context.pack in both
    modes and memory.for_file for a Claude Code request in the repository; a Codex request
    and a request without the headers still receive it."""
    org, ns = unique_org("instructions-hide"), f"app-{uuid.uuid4().hex[:6]}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    key, path = "conventions/format", "src/widgets/app.py"
    written = repo.remember(ns, key, files=[path])
    text = f"Run the formatter before each commit ({key})."
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    repo.sync_until_present(writer, [ns], [_marker(written)], loaded_by=("claude-code",))
    claude = {"X-Loom-Repo": repo.tag, "X-Loom-Client": "claude-code"}
    codex = {"X-Loom-Repo": repo.tag, "X-Loom-Client": "codex"}
    scope = {"org": org, "namespace": ns, "agent": AGENT}

    def post(op: str, body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
            r = c.post(
                f"/v1/{op}",
                json=scope | body,
                headers={"Authorization": f"Bearer {repo.admin}", **headers},
            )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
        return dict(r.json())

    def loom_search(headers: dict[str, str]) -> list[str]:
        # The tool searches the token's home namespace: the writer token's only one is `ns`.
        call = {"name": "loom_search", "arguments": {"query": text, "namespace_scope": "this"}}
        with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
            r = c.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
                headers={"Authorization": f"Bearer {writer}", **headers},
            )
        assert r.status_code == 200, r.text[:300]
        answer = r.json()["result"]
        assert not answer.get("isError"), answer
        return [h["memory_key"] for h in answer["structuredContent"]["memory"]["results"]]

    def served(headers: dict[str, str]) -> dict[str, bool]:
        """Whether each surface serves the memory to a request with `headers`."""
        search = post("memory.search", {"query": text, "namespace_scope": "this"}, headers)
        unified = post("search.query", {"query": text, "namespace_scope": "this"}, headers)
        startup = post("context.pack", {"mode": "startup", "query": ""}, headers)
        asked = post("context.pack", {"query": text}, headers)
        for_file = post("memory.for_file", {"path": path}, headers)
        cited = f"memory:{ns}/{key}"
        return {
            "memory.search": key in [h["memory_key"] for h in search["results"]],
            "search.query": key in [h["memory_key"] for h in unified["memory"]["results"]],
            "loom_search": key in loom_search(headers),
            "context.pack startup": cited
            in startup["section_meta"].get("memories", {}).get("citations", []),
            "context.pack query": cited
            in asked["section_meta"].get("memories", {}).get("citations", []),
            "memory.for_file": key in [h["memory_key"] for h in for_file["hits"]],
        }

    baseline = served({})
    everywhere = dict.fromkeys(baseline, True)
    assert baseline == everywhere
    assert served(codex) == everywhere
    assert served(claude) == dict.fromkeys(everywhere, False)
    search = post("memory.search", {"query": text, "namespace_scope": "this"}, claude)
    assert search["retrieval_work"]["in_instruction_file_dropped"] == 1
    assert post("memory.for_file", {"path": path}, claude)["in_instruction_file_dropped"] == 1
    assert "in_instruction_file_dropped" not in post("memory.for_file", {"path": path}, codex)
    [ref] = post("memory.get", {"memory_key": key}, {})["instruction_refs"]
    assert (ref["state"], ref["current"]) == ("present", True)


def test_foreign_marker_equals_random(control_plane_url: str, mint_test_token: Any) -> None:
    """A marker of another org's memory, of a same-org namespace the token cannot read, and
    a random one give the same answer: nothing tells the caller such a memory exists."""
    org, repo_id = unique_org("instructions-foreign"), uuid.uuid4().hex[:10]
    tag = uuid.uuid4().hex[:6]
    mine, hidden = f"app-{tag}", f"hidden-{tag}"
    repo = _Repo(control_plane_url, mint_test_token, org, repo_id)
    other = _Repo(control_plane_url, mint_test_token, unique_org("instructions-other"), repo_id)
    writer = mint_test_token(org=org, namespaces=[mine], roles=["writer"])

    markers = [_marker(other.remember("app", "conventions/format")), "loom:0123456789ab.01234567"]
    if _auth_enforced(control_plane_url):
        markers.append(_marker(repo.remember(hidden, "conventions/format")))
    answers = [repo.sync(writer, [mine, hidden], [m]) for m in markers]
    assert answers[0]["unmatched"] == 1
    assert answers[0]["unwritable_namespaces"] == []
    assert all(a == answers[0] for a in answers), answers


def test_erasure_deletes_the_refs(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A user erasure deletes the refs of the user's memories and leaves the watermark; a
    namespace erasure deletes every ref of the namespace."""
    org = unique_org("instructions-erasure")
    tag = uuid.uuid4().hex[:6]
    ns, kept = f"app-{tag}", f"kept-{tag}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    alice = repo.remember(ns, "conventions/format", user_id="alice")
    shared = repo.remember(ns, "conventions/lint")
    elsewhere = repo.remember(kept, "conventions/format")
    writer = mint_test_token(org=org, namespaces=[ns, kept], roles=["writer"])
    repo.sync_until_present(writer, [ns, kept], [_marker(m) for m in (alice, shared, elsewhere)])
    assert _refs(ch_client, org) == {
        (ns, "alice", "present"),
        (ns, "-", "present"),
        (ns, "-", "synced"),
        (kept, "-", "present"),
        (kept, "-", "synced"),
    }

    def erase(scope_type: str, scope_value: str) -> None:
        body = {"org": org, "scope_type": scope_type, "scope_value": scope_value}
        result = _ok(control_plane_url, repo.admin, "erasure.request", body | {"requester": "it"})
        assert result["status"] == "completed", result

    erase("user_id", "alice")
    assert (ns, "alice", "present") not in _refs(ch_client, org)
    assert (ns, "-", "synced") in _refs(ch_client, org)
    erase("namespace", ns)
    assert _refs(ch_client, org) == {(kept, "-", "present"), (kept, "-", "synced")}


# ---- memory.instructions_plan

_USER = ("source:claude-code", "source_role:user")


def _plan_until(base: str, token: str, body: dict[str, Any], *, added: int) -> dict[str, Any]:
    """The plan once it sees the memories: under the Postgres memory authority the locate
    reads ClickHouse's copy, which can lag a write by seconds."""
    for _ in range(30):
        out = _ok(base, token, "memory.instructions_plan", body)
        if len(out["added"]) + len(out["already_stated"]) + len(out["close"]) >= added:
            return out
        time.sleep(1)
    pytest.fail("the plan never saw the memories")


def test_plan_over_http_and_loom_op(control_plane_url: str, mint_test_token: Any) -> None:
    """A rule a person stated is added to AGENTS.md with its marker, over HTTP and through
    loom_op; the plan on the new text adds nothing and edits nothing."""
    org, ns = unique_org("instructions-plan"), f"app-{uuid.uuid4().hex[:6]}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    written = repo.remember(ns, "conventions/format", tags=[repo.tag, *_USER])
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"])
    body = {
        "org": org,
        "namespaces": [ns],
        "repo": repo.tag,
        "client": "claude-code",
        "include_taken_up": False,
        "files": [{"path": "AGENTS.md", "text": "# App\n"}],
    }
    out = _plan_until(control_plane_url, viewer, body, added=1)
    [entry] = out["added"]
    assert entry["memory_id"] == written["memory_id"]
    assert entry["marker"] == _marker(written)
    assert out["reason"] == "" and _marker(written) in out["new_text"]
    assert out["base_sha256"] == hashlib.sha256(b"# App\n").hexdigest()
    assert out["diff"].startswith("diff --git a/AGENTS.md b/AGENTS.md\n")

    rpc = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "loom_op",
            "arguments": {"op": "memory.instructions_plan", "arguments": body},
        },
    }
    with httpx.Client(base_url=control_plane_url, timeout=60.0) as c:
        r = c.post(
            "/mcp",
            json=rpc,
            headers={"Authorization": f"Bearer {viewer}", "Accept": "application/json"},
        )
    assert r.status_code == 200, r.text[:300]
    res = r.json()["result"]
    assert not res.get("isError"), res
    assert res["structuredContent"]["new_text"] == out["new_text"]

    again = _ok(
        control_plane_url,
        viewer,
        "memory.instructions_plan",
        body | {"files": [{"path": "AGENTS.md", "text": out["new_text"]}]},
    )
    assert (again["reason"], again["diff"], again["new_text"]) == ("all_stated", "", None)
    assert again["scanned"]["marked"] == 1


def test_exact_restatement_marked_paraphrase_close(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A file line in the rule's words gets its marker; a reworded rule is listed as close
    when the server has an embedder, and added with the `unavailable` line when it has
    none."""
    org, ns = unique_org("instructions-close"), f"app-{uuid.uuid4().hex[:6]}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    exact = repo.remember(ns, "conventions/format", tags=[repo.tag, *_USER])
    reworded = repo.remember(
        ns,
        "conventions/lint",
        value="Always run the linter before you push a branch.",
        tags=[repo.tag, *_USER],
    )
    text = (
        "# App\n\n"
        "- Run the formatter before each commit (conventions/format).\n"
        "- Lint every change locally before pushing it.\n"
    )
    body = {
        "org": org,
        "namespaces": [ns],
        "repo": repo.tag,
        "client": "claude-code",
        "include_taken_up": False,
        "files": [{"path": "AGENTS.md", "text": text}],
    }
    out = _plan_until(control_plane_url, repo.admin, body, added=2)
    [stated] = out["already_stated"]
    assert (stated["memory_id"], stated["line"], stated["applied"]) == (exact["memory_id"], 3, True)
    assert [(e["op"], e["line"]) for e in out["edits"] if e["op"] == "mark"] == [("mark", 3)]
    no_embedder = any("the server has no embedder" in u for u in out["unavailable"])
    if no_embedder:
        assert [a["memory_id"] for a in out["added"]] == [reworded["memory_id"]]
    else:
        assert reworded["memory_id"] in [c["memory_id"] for c in out["close"]] + [
            a["memory_id"] for a in out["added"]
        ]
