"""The refs leg of the code-link worker against a live ClickHouse: a memory written
through memory.set that names a PR in in-flight wording gets a ref in its repository's
trunk, a memory of a repository not indexed here keeps its numbers under its `repo:`
tag, one of no repository any more loses its refs, and a procedure gets none. Once the
item merges or closes, or a PR from a branch the text names merges, memory.get,
namespace.validate and memory.health read the memory as out of date until its writer
keeps it with memory.verify, again after a reopen and a second close, and every read that
serves it labels it: search, the loom_search text, context.pack, memory.stack and
memory.for_file. Without sign-in the session start lists the one user's memory in slot 1
until a keep over MCP that names actor "process:you" clears it. The session start of a
caller pinned to one user lists that user's memories only, and its listing holds another
memory stored under a listed key.

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._indexed_repo import registry_snapshot
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("eventrefs")
REMOTE = "https://github.com/acme/widgets.git"
ELSEWHERE = "https://github.com/acme/elsewhere.git"


@pytest.fixture(autouse=True, scope="module")
def _registry_kept() -> Iterator[None]:
    """`registry_snapshot` for the whole file, between its tests too."""
    from server.code.app.index import repo_registry

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(repo_registry, "refresh_db_repos", registry_snapshot)
        yield


@pytest.fixture
async def env(ch_client, tmp_path, monkeypatch):
    """A trunk of `acme/widgets` in the registry, and the queue's newest write."""
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.memory.store import code_links as link_store
    from server.settings import settings

    await get_client().connect()
    start = await link_store.queue_tail()
    trunk, mem = f"code-widgets-{os.urandom(3).hex()}", f"agent-refs-{os.urandom(3).hex()}"
    entry = RepoConfig(
        org=ORG,
        namespace=trunk,
        repo="acme/widgets",
        git_dir=str(tmp_path / "widgets.git"),
        git_remote=REMOTE,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    monkeypatch.setattr(settings, "memory_code_links_settle_seconds", 0)
    set_registry_repos([entry], frozenset())
    yield {"start": start, "trunk": trunk, "mem": mem}
    set_registry_repos([], frozenset())


async def _remember(
    namespace: str, key: str, value: str, remote: str | None = REMOTE, **more: Any
) -> str:
    from server.code.domain.index.remote import repo_tag
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    out = await handle_memory_set(
        MemorySetInput(
            org=ORG,
            namespace=namespace,
            agent="claude-code",
            memory_key=key,
            value=value,
            tags=[repo_tag(remote)] if remote else [],
            **more,
        )
    )
    return str(out.memory_id)


async def _pass(start: Any) -> None:
    from server.memory.app import code_link_pass, code_links

    result = code_link_pass.PassResult()
    cursor = start
    while True:
        read = result.queued
        cursor = await code_links.link_queued(cursor, 10_000, result, refused=[])
        if result.queued - read < 10_000:
            break
    assert not result.errors, result.errors


async def _refs(namespace: str, memory_id: str) -> list[tuple[str, str, str]]:
    from server.memory.store import event_refs

    rows = await event_refs.refs_for_memories(ORG, [(namespace, memory_id)])
    return sorted((r["code_namespace"], r["ref"], r["cue"]) for r in rows)


async def test_the_worker_writes_a_memorys_refs_in_its_trunk(env) -> None:
    mid = await _remember(
        env["mem"], "auth-status", "Auth refactor in progress, waiting on PR #4127."
    )
    await _pass(env["start"])
    assert await _refs(env["mem"], mid) == [(env["trunk"], "4127", "in_progress")]


async def test_a_repository_not_indexed_here_gets_tag_rows(env) -> None:
    from server.code.domain.index.remote import repo_tag

    text = "Blocked by #12 until the vendor ships."
    mid = await _remember(env["mem"], "vendor-status", text, remote=ELSEWHERE)
    await _pass(env["start"])
    assert await _refs(env["mem"], mid) == [(repo_tag(ELSEWHERE), "12", "until")]


async def test_a_memory_of_no_repository_any_more_loses_its_refs(env) -> None:
    """A rewrite drops the memory's `repo:` tag; it is in no code namespace and has no
    links, so only its refs bring its head to the leg, which tombstones them."""
    from server.core.ch import get_client
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get

    text = "The migration is in progress in #12."
    mid = await _remember(env["mem"], "migration-status", text)
    await _pass(env["start"])
    assert await _refs(env["mem"], mid) == [(env["trunk"], "12", "in_progress")]
    assert await _remember(env["mem"], "migration-status", text, remote=None) == mid
    await _pass(env["start"])
    assert await _refs(env["mem"], mid) == []
    # memory.get of a memory that names no repository carries no `events` key
    got = await handle_memory_get(
        MemoryGetInput(
            org=ORG, namespace=env["mem"], agent="claude-code", memory_key="migration-status"
        )
    )
    assert got.found and "events" not in got.model_dump(mode="json")
    rows = await get_client().query_all(
        "SELECT ref, tombstoned_at FROM loom.memory_event_refs FINAL "
        "WHERE org = {org:String} AND memory_id = {mid:UUID}",
        params={"org": ORG, "mid": mid},
    )
    assert [(r["ref"], r["tombstoned_at"] is not None) for r in rows] == [("12", True)]


async def test_a_procedure_has_no_refs(env) -> None:
    from server.code.domain.index.remote import repo_tag
    from server.memory.api.models_procedure import ProcedureAddInput
    from server.memory.app.procedure import handle_procedure_add

    out = await handle_procedure_add(
        ProcedureAddInput(
            org=ORG,
            namespace=env["mem"],
            agent="claude-code",
            name="auth refactor",
            situation="Auth refactor in progress, waiting on PR #12",
            steps=["rebase", "rerun the suite"],
            tags=[repo_tag(REMOTE)],
        )
    )
    control = await _remember(
        env["mem"], "auth-note", "Auth refactor in progress, waiting on PR #12"
    )
    await _pass(env["start"])
    assert await _refs(env["mem"], out.memory_id) == []
    assert await _refs(env["mem"], control) == [(env["trunk"], "12", "in_progress")]


# --- out of date ------------------------------------------------------------------------


async def _item(trunk: str, number: int, *, closed: bool, is_pr: bool = False) -> None:
    """A newer items-sync row of `number`: opened a day ago, open or closed (a PR merged)
    now. The mirror's times have whole seconds, so callers wait a second between a write
    and the event that follows it."""
    from server.core.ch import get_client

    now = datetime.now(UTC).replace(microsecond=0)
    await get_client().insert(
        "loom.code_gh_items",
        [
            {
                "org": ORG,
                "namespace": trunk,
                "number": number,
                "is_pr": is_pr,
                "state": "closed" if closed else "open",
                "state_reason": "completed" if closed and not is_pr else "",
                "title": "Auth refactor",
                "opened_at": now - timedelta(days=1),
                "closed_at": now if closed else None,
                "merged_at": now if closed and is_pr else None,
                "updated_at": now,
            }
        ],
    )


async def _out_of_date(namespace: str, key: str) -> dict[str, Any]:
    """What each read says of `key`: memory.get's events, validate's `event_stale` and
    memory.health's count."""
    from server.identity.api.models_namespace_catalog import NamespaceValidateInput
    from server.identity.app.namespace_validate import handle_namespace_validate
    from server.memory.api.models_admin import MemoryHealthInput
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get
    from server.memory.app.health import handle_memory_health

    got = await handle_memory_get(
        MemoryGetInput(org=ORG, namespace=namespace, agent="claude-code", memory_key=key)
    )
    report = await handle_namespace_validate(NamespaceValidateInput(org=ORG, namespace=namespace))
    stale = next(f for f in report.findings if f.check == "event_stale")
    health = await handle_memory_health(
        MemoryHealthInput(org=ORG, namespace=namespace, events_only=True)
    )
    return {
        "events": [(e.ref, e.state, e.marks) for e in got.events],
        "validate": [x["memory_key"] for x in stale.samples],
        "health": health.staleness.event_flagged,
    }


async def _keep(memory_id: str) -> None:
    """The writer's "still true", as an agent without sign-in gives it."""
    from server.memory.api.models_crud import MemoryVerifyInput
    from server.memory.app.verify import handle_memory_verify

    out = await handle_memory_verify(
        MemoryVerifyInput(org=ORG, memory_id=memory_id, actor="process:you")
    )
    assert out.found and out.changed and out.verification == "process"


async def test_a_merge_marks_the_memory_until_its_writer_keeps_it(env) -> None:
    key = "auth-status"
    mid = await _remember(env["mem"], key, "Auth refactor in progress, waiting on PR #4127.")
    await _pass(env["start"])
    await _item(env["trunk"], 4127, closed=False, is_pr=True)
    assert await _out_of_date(env["mem"], key) == {
        "events": [("#4127", "open", False)],
        "validate": [],
        "health": 0,
    }

    await asyncio.sleep(1.1)
    await _item(env["trunk"], 4127, closed=True, is_pr=True)
    assert await _out_of_date(env["mem"], key) == {
        "events": [("#4127", "merged", True)],
        "validate": [key],
        "health": 1,
    }

    await _keep(mid)
    assert await _out_of_date(env["mem"], key) == {
        "events": [("#4127", "merged", False)],
        "validate": [],
        "health": 0,
    }


async def test_a_memory_naming_a_branch_is_marked_when_its_pr_merges(env) -> None:
    """No number in the text: the PR opened from the branch merging marks the memory."""
    from server.code.store.index.rows import pr_history_row
    from server.core.ch import get_client

    key = "tokens-status"
    text = "Auth tokens work in progress on branch feat/auth-tokens."
    await _remember(env["mem"], key, text)
    await _pass(env["start"])
    assert await _out_of_date(env["mem"], key) == {
        "events": [("feat/auth-tokens", "unknown", False)],
        "validate": [],
        "health": 0,
    }

    await asyncio.sleep(1.1)
    now = datetime.now(UTC).replace(microsecond=0)
    row = pr_history_row(
        org=ORG,
        namespace=env["trunk"],
        pr_number=4127,
        title="Auth tokens",
        body_excerpt="",
        author="ana",
        files=[],
        merged_at=now,
        opened_at=now - timedelta(days=1),
        head_ref="feat/auth-tokens",
    )
    await get_client().insert("loom.code_pr_history", [row])
    assert await _out_of_date(env["mem"], key) == {
        "events": [("feat/auth-tokens", "merged", True)],
        "validate": [key],
        "health": 1,
    }


async def test_same_actor_reverify_after_reclose_clears(env) -> None:
    """The keep of a second close is the same caller's attestation of the same text:
    it writes a new one, dated after the event."""
    key = "login-status"
    mid = await _remember(env["mem"], key, "Login is flaky until issue #12 is fixed.")
    await _pass(env["start"])
    await asyncio.sleep(1.1)
    await _item(env["trunk"], 12, closed=True)
    assert (await _out_of_date(env["mem"], key))["validate"] == [key]
    await _keep(mid)
    assert (await _out_of_date(env["mem"], key))["validate"] == []

    await _item(env["trunk"], 12, closed=False)  # reopened
    assert (await _out_of_date(env["mem"], key))["events"] == [("#12", "open", False)]
    await asyncio.sleep(1.1)
    await _item(env["trunk"], 12, closed=True)
    assert (await _out_of_date(env["mem"], key))["events"] == [("#12", "closed", True)]
    await _keep(mid)
    assert await _out_of_date(env["mem"], key) == {
        "events": [("#12", "closed", False)],
        "validate": [],
        "health": 0,
    }


# --- every read labels it ---------------------------------------------------------------

AUTH_FILE = "src/widgets/auth.py"


async def _labels(namespace: str, key: str, label: str) -> dict[str, bool]:
    """Whether each read that serves `key` labels it out of date (`label` on its line, or
    its `event` on the wire)."""
    from server.memory.api.models_context import ContextPackInput
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.context_pack import handle_context_pack
    from server.memory.app.for_file import handle_memory_for_file
    from server.memory.app.search.handler import handle_memory_search
    from server.memory.app.stack import handle_memory_stack
    from server.transport.mcp_tools import _memory_section_lines

    def line_of(text: str) -> str:
        return next((ln for ln in text.splitlines() if key in ln), "")

    query = "auth refactor waiting on the PR"
    found = await handle_memory_search(
        MemorySearchInput(org=ORG, namespace=namespace, agent="*", query=query, render="reader")
    )
    hit = next(h for h in found.results if h.memory_key == key)
    plain = await handle_memory_search(
        MemorySearchInput(org=ORG, namespace=namespace, agent="*", query=query)
    )
    payload = plain.model_dump(mode="json")
    search_text = "\n".join(_memory_section_lines(payload, payload["results"], 5))
    pack = {"org": ORG, "namespace": namespace, "agent": "claude-code"}
    task = await handle_context_pack(ContextPackInput(**pack, mode="task", query=query))
    startup = await handle_context_pack(ContextPackInput(**pack, mode="startup"))
    stack = await handle_memory_stack(MemoryStackInput(**pack))
    entry = next(e for e in stack.entries if e.memory_key == key)
    hook = await handle_memory_for_file(
        MemoryForFileInput(org=ORG, namespace=namespace, path=AUTH_FILE)
    )
    (row,) = [h for h in hook.hits if h.memory_key == key]
    return {
        "search": hit.event is not None,
        "reader": label in next(p for p in found.reader_block.split("\n\n") if key in p),
        "loom_search": label in line_of(search_text),
        "pack_query": label in line_of(task.sections.get("memories", "")),
        "startup_listing": label in line_of(startup.sections.get("memories", "")),
        "memory_stack_section": label in line_of(startup.sections.get("memory_stack", "")),
        "memory_stack": entry.event is not None,
        "for_file": row.event is not None and label in line_of(hook.rendered),
    }


async def test_every_read_labels_the_out_of_date_memory(env) -> None:
    """A pinned memory naming a file, whose PR merged after it was written: every read
    labels it, a pin keeps the label, and its writer's keep lifts it."""
    from server.code.domain.index.remote import repo_tag
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.handlers import handle_memory_pin

    key = "auth-pinned"
    text = f"Auth refactor in progress in {AUTH_FILE}, waiting on PR #4200 to land."
    await _remember(env["mem"], key, text, files=[AUTH_FILE], pinned=True)
    await _pass(env["start"])
    await asyncio.sleep(1.1)
    await _item(env["trunk"], 4200, closed=True, is_pr=True)
    label = "(out of date: PR #4200 merged "
    everywhere = {
        "search": True,
        "reader": True,
        "loom_search": True,
        "pack_query": True,
        "startup_listing": True,
        "memory_stack_section": True,
        "memory_stack": True,
        "for_file": True,
    }
    assert await _labels(env["mem"], key, label) == everywhere

    pinned = await handle_memory_pin(
        MemorySetInput(
            org=ORG,
            namespace=env["mem"],
            agent="claude-code",
            memory_key=key,
            value=text,
            tags=[repo_tag(REMOTE)],
            files=[AUTH_FILE],
        )
    )
    await _pass(env["start"])
    assert await _labels(env["mem"], key, label) == everywhere

    await _keep(str(pinned.memory_id))
    assert await _labels(env["mem"], key, label) == dict.fromkeys(everywhere, False)


async def test_keep_by_memory_id_reaches_another_agents_row(env) -> None:
    """A memory written under agent `claude-code`, as the hook client writes it: over MCP
    with the token's own agent, memory.get by key finds it, memory.verify by key answers
    `found: false`, and memory.verify by the `memory_id` memory.get returned, with its
    sha, lifts the mark."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from server.transport.mcp_call import _call_tool

    key = "deploy-status"
    await _remember(env["mem"], key, "Deploy freeze until PR #4300 is merged.")
    await _pass(env["start"])
    await asyncio.sleep(1.1)
    await _item(env["trunk"], 4300, closed=True, is_pr=True)
    assert (await _out_of_date(env["mem"], key))["validate"] == [key]

    auth = AuthInfo(
        subject="keeper",
        org=ORG,
        namespaces=(env["mem"], env["trunk"]),
        roles=(Role.WRITER,),
        is_service_account=True,
    )

    async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await _call_tool(1, {"name": name, "arguments": arguments}, auth=auth)
        finally:
            set_current_auth(None)
        assert "error" not in response and not response["result"].get("isError"), response
        out: dict[str, Any] = response["result"]["structuredContent"]
        return out

    got = await call("loom_memory_get", {"org": ORG, "namespace": env["mem"], "memory_key": key})
    assert got["found"] and got["agent"] == "claude-code"
    # the tool `loom_op {op: "memory.verify"}` is rewritten into
    by_key = {"org": ORG, "namespace": env["mem"], "memory_key": key}
    assert (await call("loom_memory_verify", by_key))["found"] is False
    by_id = {"org": ORG, "memory_id": got["memory_id"], "if_match_sha256": got["content_sha256"]}
    kept = await call("loom_memory_verify", by_id)
    assert kept["found"] and kept["changed"]
    assert (await _out_of_date(env["mem"], key))["validate"] == []


# --- the session start's slot without sign-in -------------------------------------------


@pytest.mark.parametrize("posture", ["local", "compose"])
async def test_single_user_keep_over_mcp_clears(env, monkeypatch, posture: str) -> None:
    """Without sign-in a memory written with no token records no writer and is the one
    user's, so the next session start lists it in slot 1. Over MCP, which binds no HTTP
    peer, a keep that names no actor answers 422; one with actor "process:you" and the sha
    attests, and the next session start lists it no more. On a compose stack (uvicorn on
    0.0.0.0) no single user exists, and the body's actor attests as with auth off."""
    from server.auth.context import set_current_auth
    from server.code.domain.index.remote import repo_tag
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack
    from server.memory.domain import request_repo
    from server.transport.mcp_call import _call_tool
    from tests.unit.single_user import serve

    serve(monkeypatch)
    if posture == "compose":
        monkeypatch.setenv("LOOM_LISTEN_HOST", "0.0.0.0")
    set_current_auth(None)
    key = f"release-status-{posture}"
    await _remember(env["mem"], key, "Release freeze in progress until PR #4400 lands.")
    await _pass(env["start"])
    await asyncio.sleep(1.1)
    await _item(env["trunk"], 4400, closed=True, is_pr=True)

    async def slot_keys() -> list[str]:
        token = request_repo.set_request_repo(repo_tag(REMOTE))
        try:
            out = await handle_context_pack(
                ContextPackInput(
                    org=ORG,
                    namespace=env["mem"],
                    agent="claude-code",
                    mode="startup",
                    attention_slot=True,
                )
            )
        finally:
            request_repo._REQUEST_REPO.reset(token)
        assert out.out_of_date is not None
        return [i.memory_key for i in out.out_of_date.items]

    async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await _call_tool(1, {"name": name, "arguments": arguments}, auth=None)
        finally:
            set_current_auth(None)
        assert "error" not in response, response
        out: dict[str, Any] = response["result"]
        return out

    assert await slot_keys() == [key]
    got = (await call("loom_memory_get", {"org": ORG, "namespace": env["mem"], "memory_key": key}))[
        "structuredContent"
    ]
    assert got["found"]
    keep = {"org": ORG, "memory_id": got["memory_id"], "if_match_sha256": got["content_sha256"]}
    refused = await call("loom_memory_verify", keep)
    assert refused.get("isError") and "process:you" in json.dumps(refused)
    assert await slot_keys() == [key]

    kept = (await call("loom_memory_verify", keep | {"actor": "process:you"}))["structuredContent"]
    assert kept["found"] and kept["changed"] and kept["verification"] == "process"
    assert await slot_keys() == []


# --- the session start's slot under a read scope -----------------------------------------


def _backend(env: dict[str, Any], **claims: Any) -> Any:
    """A token of the service account `backend` on the memory namespace and the trunk."""
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    return AuthInfo(
        subject="backend",
        org=ORG,
        namespaces=(env["mem"], env["trunk"]),
        roles=(Role.WRITER,),
        is_service_account=True,
        **claims,
    )


async def _acting(auth: Any, call: Any) -> Any:
    """`call()` by `auth`, under the read scope the admission gate resolves for it."""
    from server.auth.context import set_current_auth
    from server.identity.domain.read_scope import read_filters_bound, resolve_read_filters

    scope = resolve_read_filters(requested=None, user_id=None, session_id=None, auth=auth)
    set_current_auth(auth)
    try:
        with read_filters_bound(auth, scope):
            return await call()
    finally:
        set_current_auth(None)


async def _session_start(env: dict[str, Any], auth: Any) -> Any:
    """The session-start pack from the repository's checkout, as the gate hands it to
    the handler: naming the user a pinned token binds."""
    from server.code.domain.index.remote import repo_tag
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack
    from server.memory.domain import request_repo

    token = request_repo.set_request_repo(repo_tag(REMOTE))
    user = {"user_id": auth.read_user_id} if auth.read_user_id else {}
    try:
        return await _acting(
            auth,
            lambda: handle_context_pack(
                ContextPackInput(
                    org=ORG,
                    namespace=env["mem"],
                    agent="claude-code",
                    mode="startup",
                    attention_slot=True,
                    **user,
                )
            ),
        )
    finally:
        request_repo._REQUEST_REPO.reset(token)


async def test_the_slot_of_a_caller_pinned_to_one_user_lists_that_users_memories(env) -> None:
    """Two memories written under tokens of one subject, each pinned to its user: the
    worker's refs carry each memory's user, so once both PRs merge the session start of
    each pinned caller lists and counts its own memory, names no keep operation, and
    holds nothing of the other's; a namespace-wide caller of that subject lists both."""
    texts = {
        "user-a": ("a-status", "Visa renewal form in progress in PR #4501."),
        "user-b": ("b-status", "Cache change in progress in PR #4502."),
    }
    for user, (key, text) in texts.items():
        pinned = _backend(env, read_user_id=user)
        await _acting(pinned, lambda k=key, t=text, u=user: _remember(env["mem"], k, t, user_id=u))
    await _pass(env["start"])
    await asyncio.sleep(1.1)
    for number in (4501, 4502):
        await _item(env["trunk"], number, closed=True, is_pr=True)

    for user, other in (("user-a", "user-b"), ("user-b", "user-a")):
        out = await _session_start(env, _backend(env, read_user_id=user))
        slot = out.out_of_date
        assert slot is not None
        assert [i.memory_key for i in slot.items] == [texts[user][0]]
        assert slot.total == 1
        assert slot.instruction and "memory.verify" not in slot.instruction
        answer = out.model_dump_json()
        assert texts[other][0] not in answer and texts[other][1] not in answer

    whole = (await _session_start(env, _backend(env))).out_of_date
    assert whole is not None
    assert sorted(i.memory_key for i in whole.items) == ["a-status", "b-status"]
    assert whole.total == 2 and "memory.verify" in whole.instruction


async def test_another_memory_under_a_listed_key_stays_in_the_session_start(env) -> None:
    """One key written in two sessions of one user. The newer text names a PR that then
    merges; the older names none. The session start of a caller pinned to that user lists
    the newer memory in `out_of_date` by its id and holds its text in no section, and
    `memories` holds the older one: the listing reads the listed row first and keeps one
    row a key, so the key's place goes to the older row only when the listed row leaves
    by its id."""
    kept, listed = "Deploys go out on Thursday mornings.", "Cache change in progress in PR #4601."
    pinned = _backend(env, read_user_id="user-b")
    ids: dict[str, str] = {}
    for session, text in (("s-old", kept), ("s-new", listed)):
        ids[session] = await _acting(
            pinned,
            lambda t=text, s=session: _remember(
                env["mem"], "b-status", t, user_id="user-b", session_id=s
            ),
        )
    await _pass(env["start"])
    await asyncio.sleep(1.1)
    await _item(env["trunk"], 4601, closed=True, is_pr=True)

    out = await _session_start(env, pinned)

    slot = out.out_of_date
    assert slot is not None
    assert [(i.memory_key, i.memory_id) for i in slot.items] == [("b-status", ids["s-new"])]
    assert listed in slot.items[0].line
    assert kept in out.sections.get("memories", "")
    assert not [name for name, body in out.sections.items() if listed in body]
