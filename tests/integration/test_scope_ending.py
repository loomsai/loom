"""Memories kept for one session or one branch end, against the running control plane and
its ClickHouse.

A session row ends once its lineage's runs in loom.agent_runs closed longer ago than
`memory_session_scope_idle_seconds`; a branch row ends once a pull request from its branch
merged after it was written, as loom.code_pr_history records it (rows built by the PR
history worker's own builder). `memory.search` labels what ended, `memory.list` lists it
under `applies="ended"`, a startup `context.pack` counts it, and the automatic surfaces
stop serving a branch row on its merged branch. The branch half runs the handlers
in-process with a registered repository; the session half goes through the server.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._resources import minted_identity, past_rate_limit, unique_org

AGENT = "claude-code"
SESSION = ["scope:session"]
REMOTE = "https://github.com/acme/widgets.git"
RUN_COLUMNS = [
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "run_id",
    "goal",
    "status",
    "started_at",
    "completed_at",
    "metadata",
]


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def _run(
    org: str,
    namespace: str,
    session: str,
    *,
    goal: str,
    started: datetime,
    completed: datetime | None,
    user: str = "-",
) -> list[Any]:
    status = "completed" if completed else "active"
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    return [org, namespace, AGENT, user, session, run_id, goal, status, started, completed, "{}"]


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "scope-ending")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


def _here(me: dict[str, str], **more: Any) -> dict[str, Any]:
    return {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, **more}


async def _ok(
    client: httpx.AsyncClient, op: str, body: dict[str, Any], **headers: str
) -> dict[str, Any]:
    r = await past_rate_limit(lambda: client.post(f"/v1/{op}", json=body, headers=headers))
    assert r.status_code == 200, (op, r.text[:400])
    return dict(r.json())


async def _hit(
    client: httpx.AsyncClient, me: dict[str, str], query: str, key: str
) -> dict[str, Any]:
    found = await _ok(
        client,
        "memory.search",
        _here(me, query=query, top_k=10),
        **{"X-Loom-Lineage": "sess-elsewhere"},
    )
    (hit,) = [h for h in found["results"] if h["memory_key"] == key]
    return dict(hit)


async def test_session_rows_end_after_their_lineage_idles(
    client: httpx.AsyncClient, me: dict[str, str], ch_client: Any
) -> None:
    old, open_ = f"sess-old-{uuid.uuid4().hex[:8]}", f"sess-open-{uuid.uuid4().hex[:8]}"
    old_text = "Keep the debug logging on while the flaky test is chased"
    open_text = "Use the staging URL for the payment calls"
    written = await _ok(
        client,
        "memory.set",
        _here(me, memory_key="debug_logging", value=old_text, tags=SESSION, session_id=old),
    )
    await _ok(
        client,
        "memory.set",
        _here(me, memory_key="staging_url", value=open_text, tags=SESSION, session_id=open_),
    )
    await _ok(client, "memory.set", _here(me, memory_key="plain_rule", value="Logs rotate daily"))
    now = _now()
    ch_client.insert(
        "loom.agent_runs",
        [
            _run(
                me["org"],
                me["namespace"],
                old,
                goal="chase the flaky test",
                started=now - timedelta(days=3),
                completed=now - timedelta(days=2),
            ),
            _run(
                me["org"],
                me["namespace"],
                open_,
                goal="wire the (payment) retries",
                started=now - timedelta(hours=1),
                completed=None,
            ),
        ],
        column_names=RUN_COLUMNS,
    )

    # memory.search on another line labels the ended row, and names the open session's
    # day and goal.
    ended = await _hit(client, me, "debug logging flaky test", "debug_logging")
    assert (ended["fact_scope"], ended["fact_scope_ended"], ended["fact_scope_label"]) == (
        "session",
        True,
        "(session ended)",
    )
    still = await _hit(client, me, "staging URL payment calls", "staging_url")
    day = datetime.fromisoformat(still["created_at"].replace("Z", "+00:00"))
    assert "fact_scope_ended" not in still
    assert still["fact_scope_label"] == (
        f'(applies to: session of {day.day} {day:%b}, "wire the payment retries")'
    )

    # memory.list lists the ended row alone under applies="ended", field by field.
    listed = await _ok(client, "memory.list", _here(me, agent="*", session_id="*", applies="ended"))
    (entry,) = listed["entries"]
    assert (
        entry["memory_key"],
        entry["value"],
        entry["session_id"],
        entry["tags"],
        entry["fact_scope"],
        entry["fact_scope_ended"],
        entry["version"],
    ) == ("debug_logging", old_text, old, SESSION, "session", True, written["version"])
    assert listed["total"] == 1
    every = await _ok(client, "memory.list", _here(me, agent="*", session_id="*"))
    flags = {e["memory_key"]: e.get("fact_scope_ended", False) for e in every["entries"]}
    assert flags == {"debug_logging": True, "staging_url": False, "plain_rule": False}

    # The startup pack counts the caller's ended rows since the time it names.
    packed = await _ok(
        client,
        "context.pack",
        _here(me, mode="startup", scoped_ended_since=(now - timedelta(days=7)).isoformat()),
    )
    assert packed["scoped_ended"] == {"count": 1, "keys": ["debug_logging"]}
    later = await _ok(
        client,
        "context.pack",
        _here(me, mode="startup", scoped_ended_since=(now - timedelta(hours=1)).isoformat()),
    )
    assert later["scoped_ended"] == {"count": 0, "keys": []}
    plain = await _ok(client, "context.pack", _here(me, mode="startup"))
    assert plain.get("scoped_ended") is None


async def test_a_narrowed_request_reads_a_sessions_end_from_its_own_runs(
    control_plane_url: str, me: dict[str, str], mint_test_token: Any, ch_client: Any
) -> None:
    """Two users keep a session memory under one session id; the first user's run under
    it closed two days ago and the second's is open. A request narrowed to a user judges
    the session ended from that user's runs: the first user's memory.search, `loom_search`
    with `include_scoped`, memory.list and startup context.pack say ended, the second's do
    not. A request that reads the whole namespace judges the id by every run under it."""
    shared = f"sess-shared-{uuid.uuid4().hex[:8]}"
    texts = {
        "u-first": ("rollout_plan", "Keep the feature flag off while the rollout is checked"),
        "u-second": ("sandbox_account", "Use the sandbox account for the billing calls"),
    }
    now = _now()
    ch_client.insert(
        "loom.agent_runs",
        [
            _run(
                me["org"],
                me["namespace"],
                shared,
                goal="check the rollout",
                started=now - timedelta(days=3),
                completed=now - timedelta(days=2),
                user="u-first",
            ),
            _run(
                me["org"],
                me["namespace"],
                shared,
                goal="wire the billing calls",
                started=now - timedelta(hours=1),
                completed=None,
                user="u-second",
            ),
        ],
        column_names=RUN_COLUMNS,
    )

    def acting(token: str) -> httpx.AsyncClient:
        headers = {"Authorization": f"Bearer {token}"}
        return httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=60)

    async def reads(
        c: httpx.AsyncClient, key: str, query: str
    ) -> tuple[bool, str, list[str], dict[str, Any]]:
        """Whether the hit `key` ended and its label, the keys listed as ended, and the
        startup pack's count. `search.query` with `include_scoped` marks and labels the
        hit as memory.search does."""
        hit = await _hit(c, me, query, key)
        found = await _ok(
            c,
            "search.query",
            _here(me, query=query, namespace_scope="this", include_scoped=True),
            **{"X-Loom-Lineage": "sess-elsewhere"},
        )
        (scoped,) = [h for h in found["memory"]["results"] if h["memory_key"] == key]
        assert (scoped.get("fact_scope_ended", False), scoped["fact_scope_label"]) == (
            hit.get("fact_scope_ended", False),
            hit["fact_scope_label"],
        )
        listed = await _ok(c, "memory.list", _here(me, agent="*", session_id="*", applies="ended"))
        since = (now - timedelta(days=7)).isoformat()
        packed = await _ok(c, "context.pack", _here(me, mode="startup", scoped_ended_since=since))
        return (
            hit.get("fact_scope_ended", False),
            hit["fact_scope_label"],
            [e["memory_key"] for e in listed["entries"]],
            packed["scoped_ended"],
        )

    answers = {}
    for user, (key, text) in texts.items():
        pinned = mint_test_token(
            org=me["org"], namespaces=["*"], subject=me["subject"], read_user_id=user
        )
        async with acting(pinned) as c:
            body = _here(me, memory_key=key, value=text, tags=SESSION, session_id=shared)
            await _ok(c, "memory.set", body | {"user_id": user})
            answers[user] = await reads(c, key, text)
    async with acting(me["token"]) as c:
        whole = [await reads(c, key, text) for key, text in texts.values()]

    assert answers["u-first"] == (
        True,
        "(session ended)",
        ["rollout_plan"],
        {"count": 1, "keys": ["rollout_plan"]},
    )
    ended, label, listed, counted = answers["u-second"]
    assert (ended, listed, counted) == (False, [], {"count": 0, "keys": []})
    assert label.startswith("(applies to: session of ") and "wire the billing calls" in label
    for ended, label, listed, counted in whole:
        assert (ended, listed, counted) == (False, [], {"count": 0, "keys": []})
        assert "wire the billing calls" in label


@pytest.fixture
async def widgets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, str]]:
    """`acme/widgets` registered under a fresh org, with its trunk code namespace and a
    memory namespace; handlers run in this process."""
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client

    await get_client().connect()
    org = unique_org("branchend")
    trunk, mem = f"code-widgets-{uuid.uuid4().hex[:6]}", f"agent-{uuid.uuid4().hex[:6]}"
    entry = RepoConfig(
        org=org,
        namespace=trunk,
        repo="acme/widgets",
        git_dir=str(tmp_path / "widgets.git"),
        git_remote=REMOTE,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([entry], frozenset())
    yield {"org": org, "trunk": trunk, "mem": mem}
    set_registry_repos([], frozenset())


@pytest.fixture
def line_reset() -> Iterator[None]:
    from server.memory.domain import request_repo

    tokens = [
        request_repo._REQUEST_REPO.set(""),
        request_repo._REQUEST_BRANCH.set(""),
        request_repo._REQUEST_LINEAGE.set(""),
    ]
    yield
    request_repo._REQUEST_LINEAGE.reset(tokens[2])
    request_repo._REQUEST_BRANCH.reset(tokens[1])
    request_repo._REQUEST_REPO.reset(tokens[0])


async def test_branch_rows_end_when_their_pull_request_merges(
    widgets: dict[str, str], line_reset: None
) -> None:
    from server.code.domain.index.remote import repo_tag
    from server.code.store.index.base import CodeRepoBase
    from server.code.store.index.rows import pr_history_row
    from server.core import ttl_cache
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory import store as memory_repo
    from server.memory.api.models_crud import MemoryListInput, MemorySetInput
    from server.memory.app import serve_line
    from server.memory.app.query import handle_memory_list_op
    from server.memory.app.write import handle_memory_set
    from server.memory.domain.request_repo import set_request_branch, set_request_repo

    org, trunk, mem = widgets["org"], widgets["trunk"], widgets["mem"]
    repo = repo_tag(REMOTE)

    async def remember(key: str, value: str, branch: str) -> None:
        await handle_memory_set(
            MemorySetInput(
                org=org,
                namespace=mem,
                agent=AGENT,
                memory_key=key,
                value=value,
                tags=["scope:branch", f"branch:{branch}", repo],
            )
        )

    await remember("cache_off", "The cache layer is disabled on this branch", "feat/x")
    await remember("fork_note", "The fork's branch keeps the old client", "feat/y")
    await asyncio.sleep(1.1)
    merged_at = _now()

    def pr(number: int, head_ref: str) -> dict[str, Any]:
        return pr_history_row(
            org=org,
            namespace=trunk,
            pr_number=number,
            title=f"PR {number}",
            body_excerpt="",
            author="dana",
            files=["src/cache.py"],
            merged_at=merged_at,
            opened_at=merged_at - timedelta(days=1),
            target_branch="main",
            head_ref=head_ref,
        )

    # A PR from the branch itself, and one from a fork whose head branch reads feat/y,
    # written as the PR history worker writes them.
    await CodeRepoBase().insert_rows("code_pr_history", [pr(1, "feat/x"), pr(2, "")])
    await asyncio.sleep(1.1)
    await remember("cache_back", "The cache layer is back on after the merge", "feat/x")

    # On the merged branch the request's line knows the merge, and the startup listing
    # serves only the row written after it.
    set_request_repo(repo)
    set_request_branch("feat/x")
    line = await serve_line.current_serve_line(org, mem)
    assert line.branch_merged_at == merged_at
    ident = memory_repo.Identity(org=org, namespace=mem, agent="*")
    served = await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, line=line)
    assert sorted(r.memory_key for r in served) == ["cache_back"]

    # The memory.list op marks the row written before the merge, and lists it under
    # "ended".
    ttl_cache.clear_all()
    set_request_branch("main")
    every = await handle_memory_list_op(
        MemoryListInput(org=org, namespace=mem, agent="*", session_id="*")
    )
    flags = {e.memory_key: e.fact_scope_ended for e in every.entries}
    assert flags == {"cache_off": True, "fork_note": False, "cache_back": False}
    ended = await handle_memory_list_op(
        MemoryListInput(org=org, namespace=mem, agent="*", session_id="*", applies="ended")
    )
    assert [(e.memory_key, e.fact_branch, e.fact_scope_ended) for e in ended.entries] == [
        ("cache_off", "feat/x", True)
    ]
    assert ended.total == 1
