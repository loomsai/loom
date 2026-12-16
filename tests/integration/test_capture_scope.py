"""Memories kept for one session, branch or person, end to end against the running
control plane.

A request names its line of work with the `x-loom-lineage`, `x-loom-branch` and
`x-loom-repo` headers, and its person is the session owner. The automatic surfaces (the
startup pack, a pack's search, the memory stack, `search.query`) serve a scoped row only on
its line; the explicit reads, and `search.query` with `include_scoped`, serve it with its
label; `memory.apply_everywhere` and its undo write versions the history reads back.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli

from server.memory.domain import fact_scope
from server.memory.domain.trust import actor_for
from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity, unique_org

AGENT = "claude-code"
REPO = "repo:0123abcdef"
SESSION = ["scope:session"]


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "capture-scope")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


def _line(lineage: str = "", branch: str = "", repo: str = "") -> dict[str, str]:
    named = {"X-Loom-Lineage": lineage, "X-Loom-Branch": branch, "X-Loom-Repo": repo}
    return {k: v for k, v in named.items() if v}


async def _ok(
    client: httpx.AsyncClient, op: str, body: dict[str, Any], **headers: str
) -> dict[str, Any]:
    r = await client.post(f"/v1/{op}", json=body, headers=headers)
    assert r.status_code == 200, (op, r.text[:400])
    return dict(r.json())


def _here(me: dict[str, str], **more: Any) -> dict[str, Any]:
    return {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, **more}


async def _set(
    client: httpx.AsyncClient,
    me: dict[str, str],
    key: str,
    value: str,
    tags: list[str],
    *,
    session_id: str = "-",
    op: str = "memory.set",
) -> dict[str, Any]:
    written = await _ok(
        client,
        op,
        _here(me, memory_key=key, value=value, tags=tags, session_id=session_id),
    )
    assert written["memory_id"], written
    return written


async def _startup(client: httpx.AsyncClient, me: dict[str, str], line: dict[str, str]) -> str:
    """What a zero-query startup pack on `line` renders."""
    packed = await _ok(client, "context.pack", _here(me, mode="startup", top_k=20), **line)
    return str(packed["rendered"])


async def _packed(
    client: httpx.AsyncClient, me: dict[str, str], query: str, line: dict[str, str]
) -> str:
    """What a task pack searched on `query`, on `line`, renders."""
    packed = await _ok(client, "context.pack", _here(me, query=query, top_k=5), **line)
    return str(packed["rendered"])


async def _hit(
    client: httpx.AsyncClient, me: dict[str, str], query: str, key: str, line: dict[str, str]
) -> dict[str, Any]:
    found = await _ok(client, "memory.search", _here(me, query=query, top_k=10), **line)
    (hit,) = [h for h in found["results"] if h["memory_key"] == key]
    return dict(hit)


# The fields a write answers or sends that its row reads back with.
_ROW_FIELDS = ("memory_id", "value", "version", "pinned", "tags", "content_sha256", "session_id")


def _row_fields(row: dict[str, Any]) -> dict[str, Any]:
    return {f: row[f] for f in _ROW_FIELDS}


async def _get(
    client: httpx.AsyncClient, me: dict[str, str], key: str, session_id: str = "-"
) -> dict[str, Any]:
    got = await _ok(client, "memory.get", _here(me, memory_key=key, session_id=session_id))
    assert got["found"] is True, got
    return got


async def test_session_row_served_in_lineage_only(client, me) -> None:
    text = "Skip the slow integration tests for the rest of this session"
    await _set(client, me, "skip_slow_tests", text, SESSION, session_id="sess-a1")
    await _set(client, me, "deploy_window", "Deploys go out on Tuesdays", [])
    assert text in await _startup(client, me, _line("sess-a1"))
    for line in (_line("sess-b2"), _line()):
        rendered = await _startup(client, me, line)
        assert text not in rendered, line
        assert "Deploys go out on Tuesdays" in rendered, "an unscoped row is served on any line"
    assert text in await _packed(client, me, "skip slow integration tests", _line("sess-a1"))
    assert text not in await _packed(client, me, "skip slow integration tests", _line("sess-b2"))
    # The lineage tag names the line a session continued under another id.
    await _set(
        client,
        me,
        "lint_first",
        "Run lint before tests",
        [*SESSION, "lineage:sess-c3"],
        session_id="sess-c4",
    )
    assert "Run lint before tests" in await _startup(client, me, _line("sess-c3"))

    # The memory stack's pinned and recent rows read the line in their statement.
    stack = _here(me, session_id="sess-a1", recent_limit=0)
    await _set(
        client,
        me,
        "pinned_note",
        "Use the staging bucket",
        SESSION,
        session_id="sess-a1",
        op="memory.pin",
    )
    keys = {
        e["memory_key"]
        for e in (await _ok(client, "memory.stack", stack, **_line("sess-a1")))["entries"]
    }
    assert "pinned_note" in keys
    other = await _ok(client, "memory.stack", stack, **_line("sess-b2"))
    assert "pinned_note" not in {e["memory_key"] for e in other["entries"]}


async def test_branch_row_on_branch_not_main(client, me) -> None:
    text = "The feature flag for the new parser stays on in this branch"
    await _set(client, me, "parser_flag", text, ["scope:branch", "branch:feat/x", REPO])
    assert text in await _startup(client, me, _line(branch="feat/x", repo=REPO))
    for line in (
        _line(branch="main", repo=REPO),
        _line(branch="feat/x", repo="repo:fedcba3210"),
        _line(branch="feat/x"),  # a branch counts only with its repository
        _line(),
    ):
        assert text not in await _startup(client, me, line), line
    hit = await _hit(client, me, "feature flag new parser", "parser_flag", _line())
    assert (hit["fact_scope"], hit["fact_branch"]) == ("branch", "feat/x")
    assert hit["fact_scope_label"] == "(branch feat/x only)"


async def test_person_row_only_for_owner(control_plane_url, mint_test_token) -> None:
    org, namespace = unique_org("capture-person"), "capture-person"
    tokens = {
        who: mint_test_token(
            org=org, namespaces=["*"], subject=f"{who}@loom.test", is_service_account=False
        )
        for who in ("dana", "eli")
    }
    me = {"org": org, "namespace": namespace}
    owner = fact_scope.person_tag(org, actor_for("dana@loom.test", is_service_account=False))
    text = "Answer in short bullet points"
    async with (
        httpx.AsyncClient(
            base_url=control_plane_url,
            headers={"Authorization": f"Bearer {tokens['dana']}"},
            timeout=60,
        ) as dana,
        httpx.AsyncClient(
            base_url=control_plane_url,
            headers={"Authorization": f"Bearer {tokens['eli']}"},
            timeout=60,
        ) as eli,
    ):
        written = await _set(dana, me, "answer_style", text, ["scope:person", owner])
        assert text in await _startup(dana, me, _line())
        assert text not in await _startup(eli, me, _line())
        mine = await _get(dana, me, "answer_style")
        theirs = await _get(eli, me, "answer_style")
        assert mine["memory_id"] == theirs["memory_id"] == written["memory_id"]
        assert (mine["fact_scope"], mine["fact_scope_label"]) == ("person", "(applies to you)")
        assert (theirs["fact_scope"], theirs["fact_scope_label"]) == (
            "person",
            "(applies to dana@loom.test)",
        )
        listed = await _ok(eli, "memory.list", _here(me, applies="person", agent="*"))
        (entry,) = listed["entries"]
        assert entry["memory_key"] == "answer_style"
        assert entry["fact_scope_label"] == "(applies to dana@loom.test)"


async def test_explicit_search_labels(client, me) -> None:
    session_text = "Keep the debug logging on while the flaky test is chased"
    await _set(client, me, "debug_logging", session_text, SESSION, session_id="sess-lab")
    await _set(
        client,
        me,
        "cache_branch",
        "The cache layer is disabled on this branch",
        ["scope:branch", "branch:feat/cache", REPO],
    )
    await _set(client, me, "plain_rule", "Logs rotate every day", [])
    query = "debug logging flaky test"
    elsewhere = await _hit(client, me, query, "debug_logging", _line("sess-other"))
    assert elsewhere["fact_scope"] == "session"
    assert elsewhere["fact_scope_label"].startswith("(applies to: session of ")
    here = await _hit(client, me, query, "debug_logging", _line("sess-lab"))
    assert here["fact_scope_label"] == "(this session only)"
    plain = await _hit(client, me, "logs rotate every day", "plain_rule", _line())
    assert {"fact_scope", "fact_branch", "fact_scope_label"}.isdisjoint(plain), plain

    # memory.list serves every scope, and `applies` narrows to one.
    listed = await _ok(client, "memory.list", _here(me, agent="*", session_id="*"))
    # A row that applies everywhere leaves the scope fields out.
    scopes = {e["memory_key"]: e.get("fact_scope", "everywhere") for e in listed["entries"]}
    assert scopes == {
        "debug_logging": "session",
        "cache_branch": "branch",
        "plain_rule": "everywhere",
    }
    for applies, key in (("session", "debug_logging"), ("branch", "cache_branch")):
        only = await _ok(
            client, "memory.list", _here(me, agent="*", session_id="*", applies=applies)
        )
        assert [e["memory_key"] for e in only["entries"]] == [key], applies


async def test_loom_search_include_scoped(client, me) -> None:
    """`search.query` serves a session memory on its own line, leaves it out on another
    and serves it there, labelled, when the call sets `include_scoped`."""
    text = "Point the integration tests at the staging cluster for this session"
    await _set(client, me, "staging_tests", text, SESSION, session_id="sess-q1")
    body = _here(me, query="integration tests staging cluster", namespace_scope="this")

    async def found(line: dict[str, str], **more: Any) -> dict[str, dict[str, Any]]:
        out = await _ok(client, "search.query", {**body, **more}, **line)
        return {h["memory_key"]: h for h in out["memory"]["results"]}

    here = (await found(_line("sess-q1")))["staging_tests"]
    assert here["fact_scope_label"] == "(this session only)"
    assert "staging_tests" not in await found(_line("sess-q2"))
    asked = (await found(_line("sess-q2"), include_scoped=True))["staging_tests"]
    assert asked["fact_scope"] == "session"
    assert asked["fact_scope_label"].startswith("(applies to: session of ")


async def test_apply_and_undo_history(client, me) -> None:
    text = "Use the mock payment gateway in this session"
    tags = [*SESSION, "lineage:sess-ap1"]
    written = await _set(client, me, "mock_gateway", text, tags, session_id="sess-ap2")
    before = await _get(client, me, "mock_gateway", "sess-ap2")
    assert text not in await _startup(client, me, _line("sess-other"))

    applied = await _ok(
        client,
        "memory.apply_everywhere",
        {
            "org": me["org"],
            "memory_id": written["memory_id"],
            "if_match_sha256": before["content_sha256"],
        },
    )
    assert applied | {"new_version": 0, "content_sha256": ""} == {
        "applied": True,
        "reason": "",
        "memory_id": written["memory_id"],
        "memory_key": "mock_gateway",
        "namespace": me["namespace"],
        "scope_before": "session",
        "scope_after": "everywhere",
        "fact_branch": "",
        "new_version": 0,
        "content_sha256": "",
        "conflict_verdict": applied["conflict_verdict"],
        "duplicate_of": applied["duplicate_of"],
    }
    after = await _get(client, me, "mock_gateway", "sess-ap2")
    # The scope goes, the provenance stays; the text, key and writer are unchanged.
    assert after["tags"] == ["lineage:sess-ap1"]
    assert "fact_scope" not in after
    assert after["version"] == applied["new_version"] > before["version"]
    assert after["content_sha256"] == applied["content_sha256"] == before["content_sha256"]
    for field in ("value", "memory_id", "agent", "user_id", "session_id", "memory_type"):
        assert after[field] == before[field], field
    assert text in await _startup(client, me, _line("sess-other"))

    again = await _ok(
        client, "memory.apply_everywhere", {"org": me["org"], "memory_id": written["memory_id"]}
    )
    assert (again["applied"], again["reason"]) == (False, "not_scoped")

    undo = {
        "org": me["org"],
        "namespace": me["namespace"],
        "memory_key": "mock_gateway",
        "agent": "*",
        "undo": True,
    }
    undone = await _ok(client, "memory.apply_everywhere", undo)
    assert (undone["applied"], undone["scope_before"], undone["scope_after"]) == (
        True,
        "everywhere",
        "session",
    )
    restored = await _get(client, me, "mock_gateway", "sess-ap2")
    assert sorted(restored["tags"]) == sorted(tags)
    assert restored["fact_scope"] == "session"
    assert restored["value"] == before["value"]
    assert text not in await _startup(client, me, _line("sess-other"))
    history = await _ok(
        client, "memory.history", _here(me, memory_key="mock_gateway", session_id="sess-ap2")
    )
    assert [sorted(r["tags"]) for r in history["rows"]] == [
        sorted(tags),
        ["lineage:sess-ap1"],
        sorted(tags),
    ]
    twice = await _ok(client, "memory.apply_everywhere", undo)
    assert (twice["applied"], twice["reason"]) == (False, "nothing_to_undo")


async def test_skill_list_finds_captured_scoped_row(client, me) -> None:
    await _set(
        client,
        me,
        "no_force_push",
        "Do not force-push this branch today",
        SESSION,
        session_id="7b0f2a52-claude-session",
    )
    call = {
        "name": "loom_op",
        "arguments": {
            "op": "memory.list",
            "arguments": {
                "org": me["org"],
                "namespace": me["namespace"],
                "tags": ["scope:session", "scope:branch"],
                "agent": "*",
                "user_id": "*",
                "session_id": "*",
                "limit": 20,
            },
        },
    }
    answered = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
        headers={"Accept": "application/json"},
    )
    assert answered.status_code == 200, answered.text[:400]
    result = answered.json()["result"]
    assert result.get("isError") is not True, result
    (entry,) = result["structuredContent"]["entries"]
    assert (entry["memory_key"], entry["fact_scope"]) == ("no_force_push", "session")


async def test_cli_applies_captured_row_by_key(
    client, me, control_plane_url, monkeypatch, tmp_path: Path, capsys
) -> None:
    key = f"skip_e2e_{uuid.uuid4().hex[:6]}"
    written = await _set(
        client,
        me,
        key,
        "Skip the end-to-end suite until the fix lands",
        SESSION,
        session_id="sess-cli",
    )
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", control_plane_url)
    monkeypatch.setenv("LOOM_API_KEY", me["token"])
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    scope = ["--namespace", me["namespace"], "--org", me["org"]]

    code = await asyncio.to_thread(cli.main, ["memory", "apply-everywhere", key, *scope])
    assert code == 0
    assert capsys.readouterr().out == (
        f"Applies everywhere now: {key} (was session only). "
        f"Undo: loom memory apply-everywhere --undo {key} --namespace {me['namespace']} "
        f"--org {me['org']}\n"
    )
    assert (await _get(client, me, key, "sess-cli"))["tags"] == []

    code = await asyncio.to_thread(cli.main, ["memory", "apply-everywhere", "--undo", key, *scope])
    assert code == 0, capsys.readouterr().out
    restored = await _get(client, me, key, "sess-cli")
    assert (restored["memory_id"], restored["tags"]) == (written["memory_id"], SESSION)


async def _searchable(
    client: httpx.AsyncClient, me: dict[str, str], query: str, keys: set[str]
) -> None:
    """Wait until an explicit search finds every key in `keys`: a write's conflict check
    reads the embedding rows, which are inserted asynchronously."""

    async def found() -> bool:
        hits = await _ok(client, "memory.search", _here(me, query=query, top_k=20))
        return keys <= {h["memory_key"] for h in hits["results"]}

    await eventually(found, description=f"{sorted(keys)} searchable")


async def test_everywhere_write_merges_past_scoped_neighbours(client, me) -> None:
    # Ten rows kept for other sessions hold the same text, each a scope of its own; an
    # everywhere write of it merges into the one everywhere row, never into one of them.
    text = "Run the database migrations before the app server starts"
    scoped = {f"migrate_first_{n}" for n in range(10)}
    for n in range(10):
        kept = await _set(
            client,
            me,
            f"migrate_first_{n}",
            text,
            [*SESSION, f"lineage:sess-mg{n}"],
            session_id=f"sess-mg{n}",
        )
        assert kept["conflict_verdict"] == "clear", kept
    await _searchable(client, me, text, scoped)
    standing = await _set(client, me, "migrate_first", text, [])
    assert standing["conflict_verdict"] == "clear", standing
    await _searchable(client, me, text, {"migrate_first"})
    again = await _ok(
        client, "memory.set", _here(me, memory_key="migrate_first_again", value=text, tags=[])
    )
    assert (again["conflict_verdict"], again["merged_into_key"]) == ("merge", "migrate_first")


async def test_scoped_write_beside_pinned_everywhere_is_stored(client, me, mint_test_token) -> None:
    # A pinned rule refuses a close write of its own scope only: the override kept for
    # this session is stored, and applying it everywhere meets the pin.
    admin = mint_test_token(org=me["org"], namespaces=["*"], roles=["admin"])
    # Fake-ngram embeddings put a near paraphrase under the default conflict threshold.
    await _ok(
        client,
        "namespace.register",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "owner_email": "itest@loom",
            "conflict_threshold": 0.6,
        },
        Authorization=f"Bearer {admin}",
    )
    rule = "Always use 2-space indentation"
    pin = await _ok(client, "memory.pin", _here(me, memory_key="indent", value=rule))
    await _searchable(client, me, rule, {"indent"})
    close = "Always use 2-space indentation throughout the project"
    refused = await client.post(
        "/v1/memory.set", json=_here(me, memory_key="indent_here", value=close, tags=[])
    )
    assert refused.status_code == 409 and "PINNED_CONFLICT" in refused.text, refused.text[:400]

    kept = await _set(client, me, "indent_here", close, SESSION, session_id="sess-pin1")
    assert kept["conflict_verdict"] == "clear", kept
    # Both rows read back as their writes answered them; the pin is untouched. An
    # everywhere row carries no `fact_scope`.
    pinned = await _get(client, me, "indent")
    sent = {"value": rule, "tags": [], "session_id": "-"}
    assert _row_fields(pinned) == _row_fields({**pin, **sent}) and pinned["pinned"] is True
    assert "fact_scope" not in pinned
    here = await _get(client, me, "indent_here", "sess-pin1")
    sent = {"value": close, "tags": SESSION, "session_id": "sess-pin1"}
    assert _row_fields(here) == _row_fields({**kept, **sent})
    assert here["fact_scope"] == "session"

    applied = await client.post(
        "/v1/memory.apply_everywhere", json={"org": me["org"], "memory_id": kept["memory_id"]}
    )
    assert applied.status_code == 409 and "PINNED_CONFLICT" in applied.text, applied.text[:400]
    # The refused apply changed neither row: every field reads as before.
    assert await _get(client, me, "indent_here", "sess-pin1") == here
    assert await _get(client, me, "indent") == pinned
